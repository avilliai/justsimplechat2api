import asyncio
import base64
import json
import logging
import time
from typing import Any

import httpx

from app.http_pool import client_transport_kwargs
from app.outlook import outlook_pool
from app.worker_mail import worker_mail

logger = logging.getLogger(__name__)

CLERK_BASE_URL = "https://clerk.justsimple.chat"
CLERK_JS_VERSION = "6.33.2"
CLERK_ORIGIN = "https://justsimple.chat"
DEFAULT_ORG_NAME = "My Organization"
TOKEN_REFRESH_MARGIN_SECONDS = 15.0
PROACTIVE_RELOGIN_WINDOW_SECONDS = 6 * 3600


class ClerkAuthError(RuntimeError):
    pass


def parse_cookies(cookie_header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in (cookie_header or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def format_cookies(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v is not None)


def has_clerk_client(cookie_header: str) -> bool:
    return bool(parse_cookies(cookie_header).get("__client"))


def decode_jwt_claims(token: str) -> dict[str, Any]:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def build_app_cookie(stored_cookie: str, session_jwt: str) -> str:
    ck = parse_cookies(stored_cookie)
    uat = ck.get("__client_uat") or str(int(time.time()))
    out: dict[str, str] = {
        "__session": session_jwt,
        "__client_uat": uat,
    }
    for name, value in ck.items():
        if name.startswith("__client_uat_"):
            suffix = name[len("__client_uat_"):]
            if suffix:
                out[f"__session_{suffix}"] = session_jwt
            out[name] = value
    return format_cookies(out)


def _merge_clerk_cookies(account: dict[str, Any], response_cookies: httpx.Cookies, replace: bool = False) -> bool:
    if not response_cookies:
        return False
    ck = {} if replace else parse_cookies(account.get("cookie", ""))
    changed = replace
    for cookie in response_cookies.jar:
        if cookie.name and cookie.value and ck.get(cookie.name) != cookie.value:
            ck[cookie.name] = cookie.value
            changed = True
    if changed:
        account["cookie"] = format_cookies(ck)
    return changed


def _jwt_monotonic_expiry(token: str) -> float:
    claims = decode_jwt_claims(token)
    exp = claims.get("exp")
    iat = claims.get("iat")
    if isinstance(exp, (int, float)) and isinstance(iat, (int, float)) and exp > iat:
        ttl = float(exp - iat)
    elif isinstance(exp, (int, float)):
        ttl = max(0.0, float(exp) - time.time())
    else:
        ttl = 45.0
    return time.monotonic() + max(5.0, ttl - TOKEN_REFRESH_MARGIN_SECONDS)


def _jwt_is_active(token: str) -> bool:
    claims = decode_jwt_claims(token)
    return bool(token) and claims.get("sts") != "pending"


def _parse_expire_at(raw: Any) -> float | None:
    if not isinstance(raw, (int, float)) or raw <= 0:
        return None
    return float(raw) / 1000.0 if raw > 1e11 else float(raw)


async def activate_clerk_client(
    client: httpx.AsyncClient,
    session_id: str | None = None,
    org_name: str = DEFAULT_ORG_NAME,
) -> tuple[str, str | None, str, float | None]:
    """Ensure the Clerk client has an active session (completing choose-organization if pending)
    and return (session_id, org_id, session_jwt, session_expire_at_unix).
    """
    params = {"_clerk_js_version": CLERK_JS_VERSION}
    base_headers = {"Origin": CLERK_ORIGIN}
    form_headers = {
        "Origin": CLERK_ORIGIN,
        "Content-Type": "application/x-www-form-urlencoded",
    }

    r_client = await client.get("/v1/client", params=params, headers=base_headers)
    if not r_client.is_success:
        raise ClerkAuthError(f"Clerk /v1/client HTTP {r_client.status_code}: {r_client.text[:400]}")
    try:
        client_payload = r_client.json()
    except ValueError as exc:
        raise ClerkAuthError(f"Clerk /v1/client non-JSON: {r_client.text[:300]!r}") from exc

    resp = client_payload.get("response", client_payload) or {}
    sessions = resp.get("sessions") or []
    target_sid = session_id or resp.get("last_active_session_id")
    session = next((s for s in sessions if s.get("id") == target_sid), None) or (sessions[0] if sessions else None)
    if not session or not session.get("id"):
        raise ClerkAuthError("Clerk client has no active session")

    sid: str = session["id"]
    org_id: str | None = session.get("last_active_organization_id")
    expire_at = _parse_expire_at(session.get("expire_at"))
    tasks = session.get("tasks") or []
    needs_org = (
        session.get("status") == "pending"
        or any(isinstance(t, dict) and t.get("key") == "choose-organization" for t in tasks)
        or not org_id
    )

    if needs_org:
        memberships = (session.get("user") or {}).get("organization_memberships") or []
        if not org_id and memberships:
            org_id = ((memberships[0] or {}).get("organization") or {}).get("id")
        if not org_id:
            r_org = await client.post(
                "/v1/organizations",
                params={**params, "_clerk_session_id": sid},
                headers=form_headers,
                data={"name": org_name},
            )
            if not r_org.is_success:
                raise ClerkAuthError(f"Clerk create organization HTTP {r_org.status_code}: {r_org.text[:400]}")
            org_data = r_org.json()
            org_obj = org_data.get("response", org_data) or {}
            org_id = org_obj.get("id")
            if not org_id:
                raise ClerkAuthError(f"Clerk create organization missing id: {org_data}")

        r_touch = await client.post(
            f"/v1/client/sessions/{sid}/touch",
            params=params,
            headers=form_headers,
            data={"active_organization_id": org_id},
        )
        if not r_touch.is_success:
            raise ClerkAuthError(f"Clerk session touch HTTP {r_touch.status_code}: {r_touch.text[:400]}")
        touch_data = r_touch.json()
        touch_resp = touch_data.get("response", touch_data) or {}
        expire_at = _parse_expire_at(touch_resp.get("expire_at")) or expire_at
        if touch_resp.get("status") == "pending":
            raise ClerkAuthError(f"Clerk session remained pending after touch: {touch_resp.get('tasks')}")

    r_tok = await client.post(
        f"/v1/client/sessions/{sid}/tokens",
        params=params,
        headers=form_headers,
    )
    if not r_tok.is_success:
        raise ClerkAuthError(f"Clerk session tokens HTTP {r_tok.status_code}: {r_tok.text[:400]}")
    tok_data = r_tok.json()
    jwt = tok_data.get("jwt") or (tok_data.get("response") or {}).get("jwt")
    if not jwt:
        raise ClerkAuthError(f"Clerk session tokens missing jwt: {tok_data}")
    if not _jwt_is_active(jwt):
        raise ClerkAuthError("Clerk session token is still pending")
    return sid, org_id, jwt, expire_at


async def relogin_clerk_account(
    account: dict[str, Any],
    proxy: str | None = None,
) -> tuple[str, str | None, str, float | None]:
    """Re-authenticate a registered Clerk account using email + password (and Outlook email_code
    if Clerk Client Trust triggers), replacing its __client cookie with a fresh 7-day session.
    Requires no Turnstile / CAPTCHA.
    """
    email = (account.get("email") or "").strip()
    password = account.get("password") or ""
    if not email or not password:
        raise ClerkAuthError("cannot re-login Clerk account without stored email and password")

    params = {"_clerk_js_version": CLERK_JS_VERSION}
    form_headers = {
        "Origin": CLERK_ORIGIN,
        "Content-Type": "application/x-www-form-urlencoded",
    }

    async with httpx.AsyncClient(
        base_url=CLERK_BASE_URL,
        **client_transport_kwargs(proxy),
        timeout=30,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r_init = await client.post("/v1/client", params=params, headers=form_headers)
        if not r_init.is_success:
            raise ClerkAuthError(f"Clerk relogin /v1/client HTTP {r_init.status_code}: {r_init.text[:300]}")

        r_si = await client.post(
            "/v1/client/sign_ins",
            params=params,
            headers=form_headers,
            data={"identifier": email, "password": password, "strategy": "password"},
        )
        try:
            si_data = r_si.json()
        except ValueError as exc:
            raise ClerkAuthError(f"Clerk sign_ins non-JSON HTTP {r_si.status_code}: {r_si.text[:300]!r}") from exc
        si_resp = si_data.get("response", si_data) or {}
        if not r_si.is_success:
            raise ClerkAuthError(f"Clerk sign_ins HTTP {r_si.status_code}: {si_data}")

        status = si_resp.get("status")
        created_sid = si_resp.get("created_session_id")
        if status in ("needs_client_trust", "needs_second_factor"):
            si_id = si_resp.get("id")
            if not si_id:
                raise ClerkAuthError(f"Clerk sign_ins missing id: {si_data}")
            mailbox = outlook_pool.find_by_address(email)
            worker_jwt: str | None = None
            existing_ids: set[str] | None = None
            if mailbox is not None:
                existing_ids = await outlook_pool.snapshot(mailbox)
            elif worker_mail.can_recover(email):
                worker_jwt = await worker_mail.recover_jwt(email)
                if not worker_jwt:
                    raise ClerkAuthError(f"Clerk client trust requires email_code, and failed to recover Cloudflare mailbox for {email}")
                existing_ids = await worker_mail.snapshot(worker_jwt)
            else:
                raise ClerkAuthError(f"Clerk client trust requires email_code, but {email} is neither in Outlook pool nor a recoverable Cloudflare domain")
            factors = si_resp.get("supported_second_factors") or []
            email_factor = next((f for f in factors if isinstance(f, dict) and f.get("strategy") == "email_code"), None)
            prep_data: dict[str, str] = {"strategy": "email_code"}
            if email_factor and email_factor.get("email_address_id"):
                prep_data["email_address_id"] = email_factor["email_address_id"]

            r_prep = await client.post(
                f"/v1/client/sign_ins/{si_id}/prepare_second_factor",
                params=params,
                headers=form_headers,
                data=prep_data,
            )
            if not r_prep.is_success:
                raise ClerkAuthError(f"Clerk prepare_second_factor HTTP {r_prep.status_code}: {r_prep.text[:400]}")

            if mailbox is not None:
                code = await outlook_pool.wait_code(mailbox, existing_ids)
            else:
                assert worker_jwt is not None
                code = await worker_mail.wait_code(worker_jwt, existing_ids)
            r_att = await client.post(
                f"/v1/client/sign_ins/{si_id}/attempt_second_factor",
                params=params,
                headers=form_headers,
                data={"strategy": "email_code", "code": code},
            )
            try:
                att_data = r_att.json()
            except ValueError as exc:
                raise ClerkAuthError(f"Clerk attempt_second_factor non-JSON HTTP {r_att.status_code}") from exc
            att_resp = att_data.get("response", att_data) or {}
            if not r_att.is_success or att_resp.get("status") != "complete":
                raise ClerkAuthError(f"Clerk attempt_second_factor HTTP {r_att.status_code}: {att_data}")
            created_sid = att_resp.get("created_session_id")
        elif status != "complete":
            raise ClerkAuthError(f"Clerk sign_ins unexpected status={status}: {si_data}")

        sid, org_id, jwt, expire_at = await activate_clerk_client(client, session_id=created_sid)
        _merge_clerk_cookies(account, client.cookies, replace=True)
        account["clerk_session_id"] = sid
        if org_id:
            account["clerk_org_id"] = org_id
        if expire_at:
            account["clerk_session_expire_at"] = expire_at
        return sid, org_id, jwt, expire_at


class ClerkSessionCache:
    def __init__(self) -> None:
        self._tokens: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, account_id: str) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[account_id] = lock
        return lock

    def invalidate(self, account_id: str) -> None:
        self._tokens.pop(account_id, None)

    def clear(self) -> None:
        self._tokens.clear()

    def needs_proactive_relogin(self, account: dict[str, Any]) -> bool:
        expire_at = account.get("clerk_session_expire_at")
        if not isinstance(expire_at, (int, float)) or expire_at <= 0:
            return False
        if not (account.get("email") and account.get("password")):
            return False
        if outlook_pool.find_by_address(account.get("email")) is None and not worker_mail.can_recover(account.get("email")):
            return False
        return (expire_at - time.time()) <= PROACTIVE_RELOGIN_WINDOW_SECONDS

    async def relogin(self, account: dict[str, Any], proxy: str | None = None) -> str:
        account_id = account.get("id") or "default"
        async with self._lock_for(account_id):
            _, _, jwt, _ = await relogin_clerk_account(account, proxy=proxy)
            self._tokens[account_id] = (jwt, _jwt_monotonic_expiry(jwt))
            return build_app_cookie(account.get("cookie", ""), jwt)

    async def get_cookie(
        self,
        account: dict[str, Any],
        proxy: str | None = None,
        force_refresh: bool = False,
        allow_relogin: bool = True,
        sync_metadata: bool = False,
    ) -> tuple[str, bool]:
        """Return (cookie_header_for_justsimple, account_mutated)."""
        stored_cookie = account.get("cookie", "")
        if not has_clerk_client(stored_cookie):
            if allow_relogin and account.get("kind") == "registered" and account.get("email") and account.get("password"):
                cookie_hdr = await self.relogin(account, proxy=proxy)
                return cookie_hdr, True
            return stored_cookie, False

        account_id = account.get("id") or "default"
        cached = self._tokens.get(account_id)
        if not force_refresh and not sync_metadata and cached and cached[1] > time.monotonic():
            return build_app_cookie(stored_cookie, cached[0]), False

        async with self._lock_for(account_id):
            cached = self._tokens.get(account_id)
            if not force_refresh and not sync_metadata and cached and cached[1] > time.monotonic():
                return build_app_cookie(account.get("cookie", ""), cached[0]), False

            ck = parse_cookies(account.get("cookie", ""))
            client_cookie = ck.get("__client", "")
            if not client_cookie:
                return account.get("cookie", ""), False

            mutated = False
            params = {"_clerk_js_version": CLERK_JS_VERSION}
            form_headers = {
                "Origin": CLERK_ORIGIN,
                "Content-Type": "application/x-www-form-urlencoded",
            }
            jar = httpx.Cookies()
            jar.set("__client", client_cookie, domain=".clerk.justsimple.chat", path="/")
            async with httpx.AsyncClient(
                base_url=CLERK_BASE_URL,
                cookies=jar,
                **client_transport_kwargs(proxy),
                timeout=20,
                follow_redirects=True,
                trust_env=False,
            ) as client:
                jwt: str | None = None
                sid = account.get("clerk_session_id")
                org_id = account.get("clerk_org_id")

                # Fast path: mint token directly when session + org are already activated
                if sid and org_id and not sync_metadata:
                    r_tok = await client.post(
                        f"/v1/client/sessions/{sid}/tokens",
                        params=params,
                        headers=form_headers,
                    )
                    if r_tok.is_success:
                        try:
                            tok_data = r_tok.json()
                        except ValueError:
                            tok_data = {}
                        candidate = tok_data.get("jwt") or (tok_data.get("response") or {}).get("jwt")
                        if candidate and _jwt_is_active(candidate):
                            jwt = candidate
                            if _merge_clerk_cookies(account, client.cookies):
                                mutated = True

                # Full path: inspect /v1/client, activate org if pending, read expire_at, mint token
                if not jwt:
                    try:
                        new_sid, new_org, jwt, expire_at = await activate_clerk_client(client, session_id=sid)
                        if account.get("clerk_session_id") != new_sid:
                            account["clerk_session_id"] = new_sid
                            mutated = True
                        if new_org and account.get("clerk_org_id") != new_org:
                            account["clerk_org_id"] = new_org
                            mutated = True
                        if expire_at and account.get("clerk_session_expire_at") != expire_at:
                            account["clerk_session_expire_at"] = expire_at
                            mutated = True
                        if _merge_clerk_cookies(account, client.cookies):
                            mutated = True
                    except ClerkAuthError:
                        if allow_relogin and account.get("email") and account.get("password"):
                            logger.info("Clerk session inactive for %s, attempting automatic re-login", account_id)
                            _, _, jwt, _ = await relogin_clerk_account(account, proxy=proxy)
                            mutated = True
                        else:
                            raise

            self._tokens[account_id] = (jwt, _jwt_monotonic_expiry(jwt))
            return build_app_cookie(account.get("cookie", ""), jwt), mutated


clerk_sessions = ClerkSessionCache()
