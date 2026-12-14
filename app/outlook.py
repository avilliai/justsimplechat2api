import asyncio
import imaplib
import json
import os
import re
import time
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from pathlib import Path

import httpx
from app.config import ROOT


def _resolve_path(raw: str | Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else ROOT / p


class OutlookUnusableError(RuntimeError):
    """Raised when an Outlook mailbox itself is unusable (e.g. revoked OAuth refresh token,
    auth failure, disabled/locked account) and should be permanently marked as used.
    """


@dataclass(frozen=True)
class OutlookAccount:
    address: str
    password: str
    client_id: str
    refresh_token: str


class OutlookMailboxPool:
    def __init__(self):
        self.path = _resolve_path(os.getenv("OUTLOOK_ACCOUNT_FILE", "outlook_accounts.txt"))
        self.used_path = _resolve_path(os.getenv("OUTLOOK_USED_FILE", "data/outlook_used.json"))
        self.token_url = os.getenv("OUTLOOK_TOKEN_URL", "https://login.microsoftonline.com/common/oauth2/v2.0/token")
        self.hosts = [x.strip() for x in os.getenv("OUTLOOK_IMAP_HOSTS", "outlook.office365.com,imap-mail.outlook.com").split(",") if x.strip()]
        self.accounts = self._load()
        self.used = self._load_used()
        self.in_use: set[str] = set()
        self.cursor = 0
        self.lock = asyncio.Lock()

    def _load(self):
        if not self.path.is_file():
            return []
        accounts = []
        for number, line in enumerate(self.path.read_text("utf-8-sig").splitlines(), 1):
            if not line.strip():
                continue
            parts = [x.strip() for x in line.split("----", 3)]
            if len(parts) != 4 or not all(parts):
                raise RuntimeError(f"invalid Outlook account format at line {number}")
            accounts.append(OutlookAccount(*parts))
        return accounts

    def _load_used(self):
        try:
            raw = json.loads(self.used_path.read_text("utf-8"))
            return {str(x).strip().lower() for x in raw if isinstance(x, str) and x.strip()}
        except (OSError, ValueError, TypeError):
            return set()

    def _save_used(self):
        self.used_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.used_path.with_suffix(".tmp")
        temp.write_text(json.dumps(sorted(self.used), indent=2) + "\n", "utf-8")
        temp.replace(self.used_path)

    async def allocate(self) -> OutlookAccount:
        """Reserve an unused Outlook mailbox in memory WITHOUT marking it permanently used.
        Callers must call mark_used(address) when registration succeeds or mailbox is unusable,
        or release(address) if the attempt failed for an unrelated/transient reason.
        """
        async with self.lock:
            total = len(self.accounts)
            for _ in range(total):
                idx = self.cursor % total
                self.cursor = (idx + 1) % total
                account = self.accounts[idx]
                addr = account.address.lower()
                if addr in self.used or addr in self.in_use:
                    continue
                self.in_use.add(addr)
                return account
        raise RuntimeError("Outlook account pool is exhausted")

    async def mark_used(self, address: str) -> None:
        addr = address.strip().lower()
        if not addr:
            return
        async with self.lock:
            self.in_use.discard(addr)
            if addr not in self.used:
                self.used.add(addr)
                self._save_used()

    async def release(self, address: str) -> None:
        addr = address.strip().lower()
        if not addr:
            return
        async with self.lock:
            self.in_use.discard(addr)

    def find_by_address(self, address: str | None) -> OutlookAccount | None:
        if not address:
            return None
        target = address.strip().lower()
        for account in self.accounts:
            if account.address.lower() == target:
                return account
        return None

    async def access_token(self, account: OutlookAccount) -> str:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            response = await client.post(
                self.token_url,
                data={
                    "client_id": account.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": account.refresh_token,
                },
            )
        if response.status_code != 200:
            body = response.text[:300]
            if response.status_code in (400, 401, 403):
                raise OutlookUnusableError(
                    f"Outlook OAuth refresh rejected for {account.address}: HTTP {response.status_code} {body}"
                )
            raise RuntimeError(f"Outlook OAuth refresh failed for {account.address}: HTTP {response.status_code}")
        token = response.json().get("access_token")
        if not token:
            raise OutlookUnusableError(f"Outlook OAuth response missing access_token for {account.address}")
        return token

    def _imap(self, account: OutlookAccount, token: str):
        auth = f"user={account.address}\x01auth=Bearer {token}\x01\x01".encode()
        last = None
        auth_failed = False
        for host in self.hosts:
            try:
                imap = imaplib.IMAP4_SSL(host, 993, timeout=20)
                imap.authenticate("XOAUTH2", lambda _: auth)
                try:
                    messages = []
                    for folder in ("INBOX", "Junk"):
                        if imap.select(folder, readonly=True)[0] != "OK":
                            continue
                        _, data = imap.search(None, "ALL")
                        for msg_id in (data[0] or b"").split()[-15:]:
                            _, raw = imap.fetch(msg_id, "(RFC822)")
                            if not raw or not isinstance(raw[0], tuple):
                                continue
                            msg = BytesParser(policy=policy.default).parsebytes(raw[0][1])
                            bodies = []
                            for part in msg.walk() if msg.is_multipart() else (msg,):
                                if part.get_content_type() in ("text/plain", "text/html"):
                                    try:
                                        bodies.append(str(part.get_content()))
                                    except Exception:
                                        pass
                            messages.append({
                                "id": str(msg.get("Message-ID") or f"{folder}:{msg_id!r}"),
                                "raw": f"{msg.get('From','')}\n{msg.get('Subject','')}\n" + "\n".join(bodies),
                            })
                    return messages
                finally:
                    try:
                        imap.logout()
                    except Exception:
                        pass
            except imaplib.IMAP4.error as exc:
                last = exc
                msg = str(exc).lower()
                if any(k in msg for k in ("authenticate", "login", "auth", "disabled", "locked", "blocked", "invalid")):
                    auth_failed = True
            except Exception as exc:
                last = exc
        if auth_failed:
            raise OutlookUnusableError(f"Outlook IMAP auth failed for {account.address}: {last}")
        raise RuntimeError(f"Outlook IMAP fetch failed for {account.address}: {last}")

    async def messages(self, account: OutlookAccount):
        token = await self.access_token(account)
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(
                "https://outlook.office.com/api/v2.0/me/messages?$top=15&$select=Id,Subject,BodyPreview,Body",
                headers={"Authorization": f"Bearer {token}"},
            )
        if response.status_code == 200:
            return [
                {
                    "id": str(x.get("Id", "")),
                    "raw": f"{x.get('Subject','')}\n{x.get('BodyPreview','')}\n{(x.get('Body') or {}).get('Content','')}",
                }
                for x in response.json().get("value", [])
            ]
        return await asyncio.to_thread(self._imap, account, token)

    async def snapshot(self, account: OutlookAccount):
        try:
            return {x["id"] for x in await self.messages(account) if x.get("id")}
        except OutlookUnusableError:
            raise
        except Exception:
            return set()

    async def wait_code(self, account: OutlookAccount, existing=None):
        seen = set(existing or ())
        deadline = time.monotonic() + max(60, float(os.getenv("POLL_TIMEOUT", "180")))
        while time.monotonic() < deadline:
            try:
                messages = await self.messages(account)
            except OutlookUnusableError:
                raise
            except Exception:
                messages = []
            for message in messages:
                if message.get("id") in seen:
                    continue
                seen.add(message.get("id"))
                raw = message.get("raw", "")
                for pattern in (r"(?:verification|verify|code|pin)[^0-9]{0,60}(\d{6})\b", r"\b(\d{6})\b"):
                    match = re.search(pattern, raw, re.I)
                    if match:
                        return match.group(1)
            await asyncio.sleep(float(os.getenv("POLL_INTERVAL", "3")))
        raise RuntimeError("verification email timeout")


outlook_pool = OutlookMailboxPool()
