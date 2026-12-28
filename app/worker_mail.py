"""Cloudflare Worker temporary email service with multi-domain rotation and recovery."""

from __future__ import annotations

import asyncio
from email import policy
from email.parser import BytesParser
import html
import json
import logging
import os
import random
import re
import string
import time

import requests

from app.config import load_registration_env

load_registration_env()
logger = logging.getLogger(__name__)


def parse_email_domains(domains_raw: str = "", single_domain: str = "") -> list[str]:
    raw = (domains_raw or "").strip()
    items: list[str] = []
    if raw:
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    items = [str(x).strip() for x in parsed if str(x).strip()]
            except Exception:
                items = []
        if not items:
            items = [p.strip() for p in raw.split(",") if p.strip()]
    if not items and (single_domain or "").strip():
        items = [single_domain.strip()]
    seen: set[str] = set()
    unique: list[str] = []
    for d in items:
        dl = d.lower()
        if dl not in seen:
            seen.add(dl)
            unique.append(d)
    return unique


def _extract_otp_from_raw(raw: str) -> str | None:
    if not raw:
        return None
    parts: list[str] = []
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw.encode("utf-8", errors="ignore"))
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() in ("text/plain", "text/html"):
                    try:
                        parts.append(str(part.get_content()))
                    except Exception:
                        pass
        else:
            try:
                parts.append(str(msg.get_content()))
            except Exception:
                pass
    except Exception:
        pass

    text = "\n".join(parts) if parts else raw
    # Strip <style>...</style> and HTML tags so CSS hex/numbers are ignored
    text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    for pat in (
        r"(?:verification\s*code|otp|passcode|code\s+is|enter\s+the\s+code)[^0-9]{0,40}(?<!\d)(\d{6})(?!\d)",
        r"(?<!\d)(\d{6})(?!\d)",
    ):
        m = re.search(pat, text, re.I)
        if m:
            return m.group(1)
    return None


class WorkerMailService:
    """Multi-domain Cloudflare Worker temp email client with bad-domain cooldown & JWT recovery."""

    def __init__(self) -> None:
        self._bad_domains: dict[str, float] = {}

    def worker_domain(self) -> str:
        return (os.getenv("WORKER_DOMAIN") or "").strip().rstrip("/")

    def admin_password(self) -> str:
        return (os.getenv("ADMIN_PASSWORD") or "").strip()

    def domains(self) -> list[str]:
        return parse_email_domains(
            os.getenv("EMAIL_DOMAINS", ""),
            os.getenv("EMAIL_DOMAIN", ""),
        )

    def is_configured(self) -> bool:
        return bool(self.worker_domain() and self.domains() and self.admin_password())

    def can_recover(self, email: str | None) -> bool:
        if not email or "@" not in email or not self.is_configured():
            return False
        domain_part = email.strip().lower().split("@", 1)[1]
        return domain_part in {d.lower() for d in self.domains()}

    def _proxies(self) -> dict[str, str] | None:
        p = (os.getenv("TEMP_EMAIL_PROXY") or "").strip()
        return {"http": p, "https": p} if p else None

    def _base_url(self) -> str:
        worker = self.worker_domain()
        if worker.startswith(("http://", "https://")):
            return worker
        return f"https://{worker}"

    def pick_domain(self, email_domain: str | None = None) -> str:
        selected = (email_domain or "").strip()
        if selected and selected.lower() != "random":
            return selected
        all_domains = self.domains()
        if not all_domains:
            raise RuntimeError("EMAIL_DOMAIN / EMAIL_DOMAINS is not configured")
        now = time.time()
        candidates = [d for d in all_domains if self._bad_domains.get(d, 0.0) <= now]
        if not candidates:
            candidates = list(all_domains)
        return random.choice(candidates)

    def mark_domain_bad(self, domain: str, reason: str = "", cooldown: float = 600.0) -> None:
        if not domain:
            return
        self._bad_domains[domain] = time.time() + cooldown
        logger.warning("Cooling down Worker domain %s for %.0fs (%s)", domain, cooldown, reason[:120])

    async def create_email(self, email_domain: str | None = None) -> tuple[str, str]:
        if not self.is_configured():
            raise RuntimeError("temporary email configuration is missing (WORKER_DOMAIN / EMAIL_DOMAINS / ADMIN_PASSWORD)")
        selected = (email_domain or "").strip()
        is_random = not selected or selected.lower() == "random"
        attempts = min(3, len(self.domains())) if is_random else 1
        base = self._base_url()
        password = self.admin_password()
        proxies = self._proxies()

        last_err: Exception | None = None
        for _ in range(max(1, attempts)):
            domain = self.pick_domain(selected)
            name = "".join(random.choices(string.ascii_lowercase, k=8)) + str(random.randint(10, 999))

            def _create():
                r = requests.post(
                    f"{base}/admin/new_address",
                    json={"enablePrefix": True, "name": name, "domain": domain},
                    headers={"x-admin-auth": password, "Content-Type": "application/json"},
                    timeout=20,
                    proxies=proxies,
                )
                r.raise_for_status()
                d = r.json()
                return d["jwt"], d["address"]

            try:
                return await asyncio.to_thread(_create)
            except Exception as exc:
                last_err = exc
                if is_random:
                    self.mark_domain_bad(domain, str(exc))
        raise RuntimeError(f"temporary mailbox creation failed ({base}): {last_err}") from last_err

    async def snapshot(self, jwt: str) -> set[str]:
        base = self._base_url()
        proxies = self._proxies()

        def _fetch():
            r = requests.get(
                f"{base}/api/mails",
                params={"limit": 20, "offset": 0},
                headers={"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"},
                timeout=20,
                proxies=proxies,
            )
            if not r.ok:
                return set()
            return {
                str(m.get("id") or hash(m.get("raw", "")))
                for m in (r.json().get("results") or [])
            }

        try:
            return await asyncio.to_thread(_fetch)
        except Exception:
            return set()

    async def wait_code(self, jwt: str, existing_ids: set[str] | None = None) -> str:
        base = self._base_url()
        proxies = self._proxies()
        deadline = time.time() + int(os.getenv("POLL_TIMEOUT", "180"))
        seen = set(existing_ids or ())
        while time.time() < deadline:
            def _fetch():
                return requests.get(
                    f"{base}/api/mails",
                    params={"limit": 20, "offset": 0},
                    headers={"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"},
                    timeout=20,
                    proxies=proxies,
                )

            r = await asyncio.to_thread(_fetch)
            if r.ok:
                for mail in r.json().get("results", []):
                    raw = mail.get("raw", "")
                    fid = str(mail.get("id") or hash(raw))
                    if fid in seen:
                        continue
                    seen.add(fid)
                    code = _extract_otp_from_raw(raw)
                    if code:
                        return code
            await asyncio.sleep(int(os.getenv("POLL_INTERVAL", "3")))
        raise RuntimeError("verification email timeout")

    async def get_address_id_by_name(self, email_or_name: str) -> int | None:
        raw = (email_or_name or "").strip()
        if not raw or not self.is_configured():
            return None
        local = raw.split("@", 1)[0]
        full_address = raw if "@" in raw else f"{local}@{self.domains()[0]}"
        base = self._base_url()
        password = self.admin_password()
        proxies = self._proxies()

        def _query():
            r = requests.get(
                f"{base}/admin/address",
                params={"query": local, "limit": 20, "offset": 0},
                headers={"x-admin-auth": password},
                timeout=15,
                proxies=proxies,
            )
            if r.status_code != 200:
                return None
            for item in r.json().get("results") or []:
                name = str(item.get("name") or "")
                if name == full_address or name == local:
                    return int(item["id"])
            return None

        try:
            return await asyncio.to_thread(_query)
        except Exception as exc:
            logger.warning("Failed to query Cloudflare address id for %s: %s", raw, exc)
            return None

    async def get_jwt_by_address_id(self, address_id: int) -> str | None:
        base = self._base_url()
        password = self.admin_password()
        proxies = self._proxies()

        def _fetch():
            r = requests.get(
                f"{base}/admin/show_password/{address_id}",
                headers={"x-admin-auth": password},
                timeout=15,
                proxies=proxies,
            )
            if r.status_code == 200:
                return r.json().get("jwt")
            return None

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as exc:
            logger.warning("Failed to recover JWT for address_id=%s: %s", address_id, exc)
            return None

    async def recover_jwt(self, email_address: str) -> str | None:
        address_id = await self.get_address_id_by_name(email_address)
        if not address_id:
            return None
        return await self.get_jwt_by_address_id(address_id)


worker_mail = WorkerMailService()
