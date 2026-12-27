import json
import logging
import time
import uuid

import httpx

from app.clerk import ClerkAuthError, clerk_sessions, has_clerk_client
from app.http_pool import client_transport_kwargs
from app.media import ExtractedMedia, MediaUploadError, extract_media_from_content, uploader
from app.proxy_pool import pool

logger = logging.getLogger(__name__)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136 Safari/537.36"
DEFAULT_MODELS = [
    "google/gemini-3.5-flash-lite",
    "openrouter/meta-llama/llama-3.1-8b-instruct",
]
_models_cache: tuple[list[str], float] = ([], 0.0)
MODELS_CACHE_TTL = 600.0


class UpstreamError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class UpstreamAuthError(UpstreamError):
    def __init__(self, message: str, status_code: int = 401):
        super().__init__(message, status_code=status_code, retryable=True)


class UpstreamRateLimitError(UpstreamError):
    def __init__(self, message: str, status_code: int = 429):
        super().__init__(message, status_code=status_code, retryable=True)


class UpstreamForbiddenError(UpstreamError):
    def __init__(self, message: str, status_code: int = 403):
        super().__init__(message, status_code=status_code, retryable=False)


def content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            x.get("text", "")
            for x in content
            if isinstance(x, dict) and x.get("type") in ("text", "input_text")
        )
    return ""


def collect_media(messages) -> list[ExtractedMedia]:
    items: list[ExtractedMedia] = []
    for m in messages or []:
        items.extend(extract_media_from_content(m.get("content")))
    return items


def to_ui_message(messages, file_parts: list[dict] | None = None):
    text_blocks = []
    img_idx = 0
    for m in messages:
        role = m.get("role", "user")
        header = f"[{role}]"
        if role in ("tool", "function"):
            meta = []
            if m.get("name"):
                meta.append(f"name={m['name']}")
            if m.get("tool_call_id"):
                meta.append(f"call_id={m['tool_call_id']}")
            if meta:
                header = f"[{role} {' '.join(meta)}]"

        chunks = []
        text = content_text(m.get("content"))
        if text:
            chunks.append(text)
        media_in_msg = extract_media_from_content(m.get("content"))
        for _ in media_in_msg:
            img_idx += 1
            chunks.append(f"[image #{img_idx} attached]")
        tool_calls = m.get("tool_calls")
        if tool_calls:
            chunks.append(f"[tool_calls]\n{json.dumps(tool_calls, ensure_ascii=False)}")
        if chunks:
            text_blocks.append(f"{header}\n" + "\n".join(chunks))

    combined_text = "\n\n".join(text_blocks)
    if not combined_text and file_parts:
        combined_text = "[user]\nPlease analyze the attached image(s)."

    ui_parts: list[dict] = [{"type": "text", "text": combined_text}]
    if file_parts:
        ui_parts.extend(file_parts)

    return {
        "id": str(uuid.uuid4()),
        "role": "user",
        "parts": ui_parts,
    }


async def fetch_available_models(force: bool = False) -> list[str]:
    global _models_cache
    cached_ids, expires_at = _models_cache
    if not force and cached_ids and time.monotonic() < expires_at:
        return list(cached_ids)
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True, trust_env=False) as c:
            r = await c.get("https://justsimple.chat/api/models", headers={"user-agent": UA})
            r.raise_for_status()
            data = r.json()
        if isinstance(data, list):
            ids = [m["id"] for m in data if isinstance(m, dict) and m.get("available") and isinstance(m.get("id"), str)]
            if ids:
                _models_cache = (ids, time.monotonic() + MODELS_CACHE_TTL)
                return list(ids)
    except Exception as exc:
        logger.warning("failed to fetch /api/models from upstream: %s", exc)
    return list(cached_ids or DEFAULT_MODELS)


async def stream(account, messages, model):
    is_clerk = has_clerk_client(account.get("cookie", ""))
    max_auth_tries = 2 if is_clerk else 1
    max_proxy_tries = 5 if pool.config.enabled else 1
    media_items = collect_media(messages)
    resolved_files: list[dict] | None = None
    tried_proxies: set[str] = set()
    last_exc: Exception | None = None

    for proxy_try in range(max_proxy_tries):
        proxy = await pool.get(account["id"], exclude=tried_proxies)
        if proxy:
            tried_proxies.add(proxy)
        reselect_proxy = False

        for auth_try in range(max_auth_tries):
            try:
                cookie_header, _ = await clerk_sessions.get_cookie(
                    account,
                    proxy=proxy,
                    force_refresh=(auth_try > 0),
                    allow_relogin=False,
                )
            except ClerkAuthError as exc:
                clerk_sessions.invalidate(account["id"])
                account["alive"] = False
                raise UpstreamAuthError(str(exc), status_code=401) from exc
            except Exception as exc:
                last_exc = exc
                await pool.fail(account["id"], proxy, reason=str(exc))
                if proxy and proxy_try + 1 < max_proxy_tries:
                    reselect_proxy = True
                    break
                raise

            if media_items and resolved_files is None:
                try:
                    resolved_files = await uploader.resolve_many(
                        media_items,
                        cookie_header=cookie_header if is_clerk else "",
                        proxy=proxy,
                    )
                except MediaUploadError as exc:
                    retryable = exc.status_code >= 500
                    raise UpstreamError(str(exc), status_code=exc.status_code, retryable=retryable) from exc

            chat_id = str(uuid.uuid4())
            payload = {
                "id": chat_id,
                "message": to_ui_message(messages, file_parts=resolved_files),
                "selectedChatModel": model,
                "modelParameters": {},
                "autoRouterEnabled": False,
                "connectorsEnabled": True,
                "clientTimezone": "Asia/Shanghai",
            }
            headers = {
                "accept": "text/event-stream",
                "content-type": "application/json",
                "origin": "https://justsimple.chat",
                "referer": "https://justsimple.chat/chat",
                "cookie": cookie_header,
                "user-agent": UA,
            }

            started = time.perf_counter()
            got = False
            try:
                async with httpx.AsyncClient(
                    **client_transport_kwargs(proxy),
                    timeout=httpx.Timeout(600, connect=20),
                    trust_env=False,
                ) as c:
                    async with c.stream(
                        "POST",
                        "https://justsimple.chat/api/chat",
                        headers=headers,
                        json=payload,
                    ) as r:
                        if r.status_code != 200:
                            body = (await r.aread()).decode(errors="replace")[:500]
                            if r.status_code == 401:
                                clerk_sessions.invalidate(account["id"])
                                if auth_try + 1 < max_auth_tries:
                                    continue
                                account["alive"] = False
                                raise UpstreamAuthError(f"upstream HTTP 401: {body}", status_code=401)
                            if r.status_code == 429:
                                lowered_body = body.lower()
                                if proxy and any(k in lowered_body for k in ("ip", "guestip", "too many requests from")):
                                    await pool.fail(account["id"], proxy, cooldown=1800, reason=f"HTTP 429 IP limit: {body[:120]}")
                                    if proxy_try + 1 < max_proxy_tries:
                                        last_exc = UpstreamRateLimitError(f"upstream HTTP 429: {body}", status_code=429)
                                        reselect_proxy = True
                                        break
                                else:
                                    account["remaining"] = 0
                                raise UpstreamRateLimitError(f"upstream HTTP 429: {body}", status_code=429)
                            if r.status_code in (400, 403, 404, 422):
                                raise UpstreamForbiddenError(f"upstream HTTP {r.status_code}: {body}", status_code=r.status_code)
                            raise UpstreamError(f"upstream HTTP {r.status_code}: {body}", status_code=r.status_code)

                        async for line in r.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if not raw or raw == "[DONE]":
                                continue
                            try:
                                event = json.loads(raw)
                            except ValueError:
                                continue
                            if not isinstance(event, dict):
                                continue
                            etype = event.get("type")
                            if etype == "text-delta" and isinstance(event.get("delta"), str):
                                delta = event["delta"]
                                if delta:
                                    got = True
                                    yield delta
                            elif etype == "error":
                                err_text = event.get("errorText") or "upstream stream error"
                                lowered = err_text.lower()
                                if any(k in lowered for k in ("rate limit", "daily limit", "quota", "limit reached")):
                                    account["remaining"] = 0
                                    raise UpstreamRateLimitError(err_text, status_code=429)
                                raise UpstreamError(err_text)

                        if not got:
                            raise UpstreamError("upstream returned no text")
                        await pool.succeed(proxy, latency_ms=round((time.perf_counter() - started) * 1000))
                        if isinstance(account.get("remaining"), int) and account["remaining"] > 0:
                            account["remaining"] -= 1
                        return
            except (UpstreamAuthError, UpstreamRateLimitError, UpstreamForbiddenError):
                raise
            except Exception as exc:
                last_exc = exc
                await pool.fail(account["id"], proxy, reason=str(exc))
                if not got and proxy and proxy_try + 1 < max_proxy_tries:
                    logger.warning("proxy %s failed before stream started (%s); reselecting another proxy", proxy_try + 1, exc)
                    reselect_proxy = True
                    break
                raise

        if not reselect_proxy:
            break

    if last_exc is not None:
        raise last_exc
