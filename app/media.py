import asyncio
import base64
from dataclasses import dataclass
import hashlib
import ipaddress
import logging
import mimetypes
import os
import re
import secrets
import socket
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import env_bool
from app.http_pool import client_transport_kwargs

logger = logging.getLogger(__name__)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136 Safari/537.36"

DATA_URL_RE = re.compile(r"^data:([^;,]+)?(;base64)?,(.*)$", re.I | re.S)

MIME_NORMALIZE = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "image/x-png": "image/png",
}

MIME_TO_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "application/pdf": "pdf",
    "text/plain": "txt",
    "text/markdown": "md",
}

EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
}

ALLOWED_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif", "application/pdf"}


class MediaUploadError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ExtractedMedia:
    source_url: str
    media_type: str = ""
    filename: str = ""
    raw_bytes: bytes | None = None


def detect_media_type(data: bytes | None = None, hint: str = "", filename: str = "") -> tuple[str, str]:
    """Detect normalized (mime_type, extension) using magic bytes first, then hint/filename."""
    if data:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png", "png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg", "jpg"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp", "webp"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif", "gif"
        if data.startswith(b"%PDF-"):
            return "application/pdf", "pdf"

    norm_hint = MIME_NORMALIZE.get((hint or "").split(";", 1)[0].strip().lower(), (hint or "").split(";", 1)[0].strip().lower())
    if norm_hint in MIME_TO_EXT:
        return norm_hint, MIME_TO_EXT[norm_hint]

    if filename:
        low = filename.lower()
        for ext, mime in EXT_TO_MIME.items():
            if low.endswith(ext):
                return mime, ext.lstrip(".")
        guessed, _ = mimetypes.guess_type(filename)
        if guessed:
            guessed = MIME_NORMALIZE.get(guessed.lower(), guessed.lower())
            if guessed in MIME_TO_EXT:
                return guessed, MIME_TO_EXT[guessed]

    if norm_hint.startswith("image/"):
        ext = norm_hint.split("/", 1)[1].split("+", 1)[0] or "png"
        return norm_hint, ext
    return "image/png", "png"


def _filename_from_url(url: str, ext: str) -> str:
    try:
        path = urlsplit(url).path
        base = path.rsplit("/", 1)[-1].strip()
        if base and "." in base and len(base) <= 80 and re.fullmatch(r"[A-Za-z0-9._-]+", base):
            return base
    except Exception:
        pass
    return f"img_{secrets.token_hex(5)}.{ext}"


def _decode_data_url(data_url: str, max_bytes: int) -> tuple[bytes, str]:
    match = DATA_URL_RE.match((data_url or "").strip())
    if not match:
        raise MediaUploadError("invalid data URL for image attachment", status_code=400)
    mime_hint = (match.group(1) or "").strip().lower()
    is_b64 = bool(match.group(2))
    payload = (match.group(3) or "").strip()
    if not is_b64:
        raise MediaUploadError("only base64-encoded data URLs are supported for images", status_code=400)
    # Quick pre-check before allocating full decoded buffer
    if len(payload) > int(max_bytes * 1.4) + 128:
        raise MediaUploadError(f"image exceeds maximum size of {max_bytes // (1024 * 1024)} MB", status_code=413)
    try:
        raw = base64.b64decode(payload, validate=False)
    except Exception as exc:
        raise MediaUploadError(f"invalid base64 image payload: {exc}", status_code=400) from exc
    if not raw:
        raise MediaUploadError("empty image payload", status_code=400)
    if len(raw) > max_bytes:
        raise MediaUploadError(f"image exceeds maximum size of {max_bytes // (1024 * 1024)} MB", status_code=413)
    return raw, mime_hint


def _is_safe_public_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.strip().lower()
        if host in ("localhost", "ip6-localhost") or host.endswith(".local"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            return bool(ip.is_global and not ip.is_private and not ip.is_loopback and not ip.is_link_local and not ip.is_reserved)
        except ValueError:
            # Resolve hostname and verify none of its IPs are private/loopback/link-local
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            if not infos:
                return False
            for info in infos:
                ip = ipaddress.ip_address(info[4][0])
                if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                    return False
            return True
    except Exception:
        return False


def extract_media_from_content(content: Any) -> list[ExtractedMedia]:
    """Extract all image/file entries from an OpenAI/Responses/Anthropic message content list."""
    if not isinstance(content, list):
        return []
    items: list[ExtractedMedia] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = (part.get("type") or "").strip().lower()
        if ptype in ("image_url", "input_image"):
            val = part.get("image_url")
            url = val.get("url", "") if isinstance(val, dict) else (val if isinstance(val, str) else "")
            url = (url or "").strip()
            if url:
                items.append(ExtractedMedia(source_url=url))
        elif ptype == "image":
            # Support Anthropic-style {type:"image", source:{type:"base64", media_type, data}} or {url:...}
            src = part.get("source")
            if isinstance(src, dict) and src.get("type") == "base64" and src.get("data"):
                mt = src.get("media_type") or "image/png"
                items.append(ExtractedMedia(source_url=f"data:{mt};base64,{src['data']}", media_type=mt))
            elif isinstance(src, dict) and src.get("url"):
                items.append(ExtractedMedia(source_url=str(src["url"]).strip(), media_type=src.get("media_type") or ""))
            elif isinstance(part.get("url"), str) and part["url"].strip():
                items.append(ExtractedMedia(source_url=part["url"].strip(), media_type=part.get("mediaType") or ""))
        elif ptype == "file":
            fobj = part.get("file") if isinstance(part.get("file"), dict) else part
            fdata = (fobj.get("file_data") or fobj.get("url") or "").strip()
            fname = (fobj.get("filename") or fobj.get("name") or "").strip()
            mt = (fobj.get("mediaType") or fobj.get("mime_type") or "").strip()
            if fdata:
                if not fdata.startswith(("http://", "https://", "data:")):
                    # Raw base64 in OpenAI file.file_data
                    mime, _ = detect_media_type(hint=mt, filename=fname)
                    fdata = f"data:{mime};base64,{fdata}"
                items.append(ExtractedMedia(source_url=fdata, media_type=mt, filename=fname))
    return items


def has_media(messages: list[dict[str, Any]]) -> bool:
    return any(extract_media_from_content(m.get("content")) for m in (messages or []))


class MediaStore:
    """In-memory ephemeral store for self-hosted HTTPS media URLs (GET /media/{token}.{ext})."""

    def __init__(self, ttl_seconds: float = 900.0, max_items: int = 200):
        self.ttl_seconds = ttl_seconds
        self.max_items = max_items
        self._items: dict[str, tuple[bytes, str, float]] = {}

    def _prune(self, now: float) -> None:
        expired = [k for k, (_, _, exp) in self._items.items() if exp <= now]
        for k in expired:
            self._items.pop(k, None)
        while len(self._items) >= self.max_items:
            oldest = next(iter(self._items))
            self._items.pop(oldest, None)

    def put(self, data: bytes, media_type: str, ext: str) -> str:
        now = time.time()
        self._prune(now)
        key = f"{secrets.token_urlsafe(18)}.{ext}"
        self._items[key] = (data, media_type, now + self.ttl_seconds)
        return key

    def get(self, key: str) -> tuple[bytes, str] | None:
        item = self._items.get(key)
        if not item:
            return None
        data, media_type, exp = item
        if exp <= time.time():
            self._items.pop(key, None)
            return None
        return data, media_type


class MediaUploader:
    """Resolves OpenAI image/file parts into upstream justsimple.chat `type: "file"` parts
    with HTTPS URLs.

    Resolution order for base64 / non-HTTPS media:
      1. In-memory SHA-256 deduplication cache (avoids re-uploading on retries / multi-turn).
      2. Self-hosted HTTPS media URL when PUBLIC_BASE_URL starts with https://.
      3. Native upstream POST https://justsimple.chat/api/files/upload (with 5-min 5xx circuit breaker).
      4. Verified auto-expiring anonymous HTTPS upload fallbacks (envs.sh, qu.ax).
    """

    def __init__(self):
        self.store = MediaStore(
            ttl_seconds=max(60.0, float(os.getenv("IMAGE_LOCAL_TTL_SECONDS", "900"))),
            max_items=max(20, int(os.getenv("IMAGE_LOCAL_MAX_ITEMS", "200"))),
        )
        self._cache: dict[str, tuple[dict[str, str], float]] = {}
        self._upstream_broken_until: float = 0.0

    @property
    def max_bytes(self) -> int:
        mb = max(1, int(os.getenv("IMAGE_MAX_MB", "20")))
        return mb * 1024 * 1024

    @property
    def cache_ttl(self) -> float:
        return max(60.0, float(os.getenv("IMAGE_CACHE_TTL_SECONDS", "1800")))

    @property
    def public_base_url(self) -> str:
        return os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")

    @property
    def try_upstream(self) -> bool:
        return env_bool("IMAGE_UPLOAD_TRY_UPSTREAM", True)

    @property
    def providers(self) -> list[str]:
        raw = os.getenv("IMAGE_UPLOAD_PROVIDERS", "envs,quax")
        return [x.strip().lower() for x in raw.split(",") if x.strip()]

    def _cache_get(self, digest: str) -> dict[str, str] | None:
        entry = self._cache.get(digest)
        if not entry:
            return None
        part, exp = entry
        if exp <= time.time():
            self._cache.pop(digest, None)
            return None
        return dict(part)

    def _cache_put(self, digest: str, part: dict[str, str]) -> None:
        now = time.time()
        if len(self._cache) > 500:
            for k in list(self._cache.keys())[:150]:
                self._cache.pop(k, None)
        self._cache[digest] = (dict(part), now + self.cache_ttl)

    async def _download_http_image(self, url: str) -> tuple[bytes, str]:
        if not _is_safe_public_url(url):
            raise MediaUploadError("blocked unsafe or non-public image URL", status_code=400)
        proxy = os.getenv("IMAGE_UPLOAD_PROXY", "").strip() or None
        kwargs = {"proxy": proxy, "trust_env": False} if proxy else {"trust_env": True}
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=True, **kwargs) as c:
                async with c.stream("GET", url, headers={"user-agent": UA}) as r:
                    if r.status_code != 200:
                        raise MediaUploadError(f"failed to fetch image URL: HTTP {r.status_code}", status_code=400)
                    ctype = (r.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    chunks: list[bytes] = []
                    total = 0
                    async for ch in r.aiter_bytes(chunk_size=16384):
                        total += len(ch)
                        if total > self.max_bytes:
                            raise MediaUploadError(f"remote image exceeds {self.max_bytes // (1024 * 1024)} MB", status_code=413)
                        chunks.append(ch)
                    data = b"".join(chunks)
                    if not data:
                        raise MediaUploadError("remote image URL returned empty body", status_code=400)
                    return data, ctype
        except MediaUploadError:
            raise
        except Exception as exc:
            raise MediaUploadError(f"failed to download image URL: {exc}", status_code=400) from exc

    async def _upload_upstream(
        self,
        data: bytes,
        filename: str,
        media_type: str,
        cookie_header: str,
        proxy: str | None,
    ) -> dict[str, str] | None:
        if not self.try_upstream or not cookie_header or time.time() < self._upstream_broken_until:
            return None
        try:
            async with httpx.AsyncClient(
                **client_transport_kwargs(proxy),
                timeout=httpx.Timeout(30, connect=12),
                trust_env=False,
            ) as c:
                r = await c.post(
                    "https://justsimple.chat/api/files/upload",
                    headers={
                        "origin": "https://justsimple.chat",
                        "referer": "https://justsimple.chat/chat",
                        "cookie": cookie_header,
                        "user-agent": UA,
                    },
                    files={"file": (filename, data, media_type)},
                )
            if r.status_code == 200:
                body = r.json()
                url = (body.get("url") or "").strip()
                if url.startswith("https://"):
                    return {
                        "type": "file",
                        "mediaType": body.get("contentType") or media_type,
                        "url": url,
                        "name": filename or body.get("pathname") or "image.png",
                    }
            if r.status_code >= 500:
                self._upstream_broken_until = time.time() + 300.0
                logger.warning("justsimple.chat /api/files/upload returned HTTP %s; pausing upstream upload for 300s", r.status_code)
            else:
                logger.warning("justsimple.chat /api/files/upload returned HTTP %s: %s", r.status_code, r.text[:160])
        except Exception as exc:
            logger.warning("upstream /api/files/upload failed: %s", exc)
        return None

    async def _upload_envs(self, data: bytes, filename: str, media_type: str) -> str | None:
        proxy = os.getenv("IMAGE_UPLOAD_PROXY", "").strip() or None
        kwargs = {"proxy": proxy, "trust_env": False} if proxy else {"trust_env": True}
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, **kwargs) as c:
            r = await c.post(
                "https://envs.sh",
                headers={"user-agent": UA},
                data={"expires": "1"},
                files={"file": (filename, data, media_type)},
            )
        if r.status_code != 200:
            logger.warning("envs.sh upload failed HTTP %s: %s", r.status_code, r.text[:160])
            return None
        url = (r.text or "").strip().splitlines()[0].strip() if (r.text or "").strip() else ""
        return url if url.startswith("https://") else None

    async def _upload_tmpfiles(self, data: bytes, filename: str, media_type: str) -> str | None:
        # tmpfiles.org rejects 1-char stems; ensure clean >= 6-char stem
        safe_name = filename if len(filename.rsplit(".", 1)[0]) >= 3 else f"img_{secrets.token_hex(4)}.{filename.rsplit('.', 1)[-1]}"
        proxy = os.getenv("IMAGE_UPLOAD_PROXY", "").strip() or None
        kwargs = {"proxy": proxy, "trust_env": False} if proxy else {"trust_env": True}
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, **kwargs) as c:
            r = await c.post(
                "https://tmpfiles.org/api/v1/upload",
                headers={"user-agent": UA},
                files={"file": (safe_name, data, media_type)},
            )
        if r.status_code != 200:
            logger.warning("tmpfiles upload failed HTTP %s: %s", r.status_code, r.text[:160])
            return None
        body = r.json()
        raw_url = ((body.get("data") or {}).get("url") or "").strip()
        if "tmpfiles.org/" not in raw_url:
            return None
        raw_url = raw_url.replace("http://", "https://", 1)
        if "/dl/" not in raw_url:
            raw_url = raw_url.replace("tmpfiles.org/", "tmpfiles.org/dl/", 1)
        return raw_url

    async def _upload_quax(self, data: bytes, filename: str, media_type: str) -> str | None:
        proxy = os.getenv("IMAGE_UPLOAD_PROXY", "").strip() or None
        kwargs = {"proxy": proxy, "trust_env": False} if proxy else {"trust_env": True}
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, **kwargs) as c:
            r = await c.post(
                "https://qu.ax/upload.php",
                headers={"user-agent": UA},
                data={"expiry": "1"},
                files={"files[]": (filename, data, media_type)},
            )
        if r.status_code != 200:
            logger.warning("qu.ax upload failed HTTP %s: %s", r.status_code, r.text[:160])
            return None
        body = r.json()
        files = body.get("files") or []
        url = (files[0].get("url") or "").strip() if files and isinstance(files[0], dict) else ""
        return url if url.startswith("https://") else None

    async def resolve_one(
        self,
        item: ExtractedMedia,
        *,
        cookie_header: str = "",
        proxy: str | None = None,
    ) -> dict[str, str]:
        src = item.source_url.strip()

        # 1. Direct HTTPS URL passthrough (fast path, verified accepted by justsimple.chat /api/chat)
        if src.startswith("https://"):
            if not _is_safe_public_url(src):
                raise MediaUploadError("blocked unsafe or non-public HTTPS image URL", status_code=400)
            media_type, ext = detect_media_type(hint=item.media_type, filename=item.filename or urlsplit(src).path)
            return {
                "type": "file",
                "mediaType": media_type,
                "url": src,
                "name": item.filename or _filename_from_url(src, ext),
            }

        # 2. Decode data URL or fetch plain HTTP URL into raw bytes
        if src.startswith("data:"):
            raw, hint = _decode_data_url(src, self.max_bytes)
            media_type, ext = detect_media_type(raw, hint=item.media_type or hint, filename=item.filename)
        elif src.startswith("http://"):
            raw, hint = await self._download_http_image(src)
            media_type, ext = detect_media_type(raw, hint=item.media_type or hint, filename=item.filename or urlsplit(src).path)
        else:
            raise MediaUploadError("unsupported image URL scheme (expected https://, http://, or data:...;base64,...)", status_code=400)

        digest = hashlib.sha256(raw).hexdigest()
        cached = self._cache_get(digest)
        if cached:
            return cached

        filename = item.filename or f"img_{digest[:10]}.{ext}"
        if "." not in filename:
            filename = f"{filename}.{ext}"

        # 3a. Self-hosted HTTPS media endpoint (when PUBLIC_BASE_URL=https://... is configured)
        base = self.public_base_url
        if base.startswith("https://"):
            token_key = self.store.put(raw, media_type, ext)
            part = {
                "type": "file",
                "mediaType": media_type,
                "url": f"{base}/media/{token_key}",
                "name": filename,
            }
            self._cache_put(digest, part)
            return part

        # 3b. Upstream native /api/files/upload (automatically resumes when upstream R2 is healthy)
        up_part = await self._upload_upstream(raw, filename, media_type, cookie_header, proxy)
        if up_part:
            self._cache_put(digest, up_part)
            return up_part

        # 3c. Auto-expiring anonymous HTTPS upload fallbacks
        errors: list[str] = []
        for provider in self.providers:
            try:
                url = None
                if provider in ("envs", "envs.sh"):
                    url = await self._upload_envs(raw, filename, media_type)
                elif provider in ("quax", "qu.ax"):
                    url = await self._upload_quax(raw, filename, media_type)
                elif provider == "tmpfiles":
                    url = await self._upload_tmpfiles(raw, filename, media_type)
                if url and url.startswith("https://"):
                    part = {
                        "type": "file",
                        "mediaType": media_type,
                        "url": url,
                        "name": filename,
                    }
                    self._cache_put(digest, part)
                    return part
                errors.append(f"{provider}: empty response")
            except Exception as exc:
                errors.append(f"{provider}: {type(exc).__name__}: {exc}")

        raise MediaUploadError(
            "failed to upload image attachment for upstream vision (" + "; ".join(errors or ["no providers configured"]) + ")",
            status_code=502,
        )

    async def resolve_many(
        self,
        items: list[ExtractedMedia],
        *,
        cookie_header: str = "",
        proxy: str | None = None,
    ) -> list[dict[str, str]]:
        if not items:
            return []
        return list(await asyncio.gather(*(self.resolve_one(x, cookie_header=cookie_header, proxy=proxy) for x in items)))


uploader = MediaUploader()
