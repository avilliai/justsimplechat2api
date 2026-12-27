from datetime import datetime, timezone
from pathlib import Path
import asyncio, json, logging, os, random, socket, time, uuid
import httpx
from app.clerk import ClerkAuthError, clerk_sessions
from app.config import ROOT
from app.http_pool import client_transport_kwargs
from app.proxy_pool import pool

logger = logging.getLogger(__name__)

TRANSIENT_FAILURE_THRESHOLD = 3


def _resolve_path(raw: str | Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else ROOT / p


def _reset_passed(reset_at: str | None) -> bool:
    if not reset_at or not isinstance(reset_at, str):
        return False
    try:
        dt = datetime.fromisoformat(reset_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= dt
    except ValueError:
        return False


def is_transient_network_error(exc: Exception) -> bool:
    if isinstance(exc, ClerkAuthError):
        return False
    if isinstance(exc, (httpx.TransportError, socket.gaierror, TimeoutError, ConnectionError)):
        return True
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "temporary failure in name resolution",
            "name or service not known",
            "nodename nor servname",
            "getaddrinfo failed",
            "server disconnected",
            "connection reset",
            "timed out",
        )
    )


def keep_alive_interval_seconds(enabled_count: int) -> float:
    window = max(60.0, float(os.getenv("KEEP_ALIVE_MINUTES", "30")) * 60.0)
    min_delay = max(0.5, float(os.getenv("KEEP_ALIVE_MIN_DELAY", "2.0")))
    max_delay = max(min_delay, float(os.getenv("KEEP_ALIVE_MAX_DELAY", "60.0")))
    base = window / max(1, enabled_count)
    return max(min_delay, min(max_delay, base))


class AccountManager:
    def __init__(self, path=None):
        self.path = _resolve_path(path or os.getenv("ACCOUNT_FILE", "data/accounts.json"))
        self.items = []
        self.lock = asyncio.Lock()
        self.cursor = 0

    async def load(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                self.items = json.loads(self.path.read_text("utf-8"))
            except (ValueError, OSError):
                self.items = []

    async def save(self):
        async with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(self.items, ensure_ascii=False, indent=2), "utf-8")
            temp.replace(self.path)

    async def add(self, account):
        account = {
            "id": str(uuid.uuid4()),
            "enabled": True,
            "alive": True,
            "failures": 0,
            "transient_failures": 0,
            "remaining": None,
            "limit": None,
            "reset_at": None,
            "created_at": time.time(),
            "last_check": 0,
            "last_error": "",
            **account,
        }
        self.items.append(account)
        await self.save()
        return account

    async def select(self, prefer_registered: bool = False):
        usable = [
            x
            for x in self.items
            if x.get("enabled", True)
            and x.get("alive", True)
            and (x.get("remaining") != 0 or _reset_passed(x.get("reset_at")))
        ]
        if not usable:
            raise RuntimeError("no active justsimple.chat account; register or import one in dashboard")
        if prefer_registered:
            registered = [x for x in usable if x.get("kind") == "registered"]
            if registered:
                usable = registered
        item = usable[self.cursor % len(usable)]
        self.cursor += 1
        return item

    async def check(self, item, allow_relogin: bool = True, retries: int = 3):
        was_alive = bool(item.get("alive", False)) and bool(item.get("last_check"))
        last_exc: Exception | None = None
        proxy: str | None = None
        max_attempts = max(1, int(retries))

        for attempt in range(1, max_attempts + 1):
            proxy = await pool.get(item["id"])
            try:
                if allow_relogin and clerk_sessions.needs_proactive_relogin(item):
                    cookie_header = await clerk_sessions.relogin(item, proxy=proxy)
                else:
                    cookie_header, _ = await clerk_sessions.get_cookie(
                        item,
                        proxy=proxy,
                        force_refresh=True,
                        allow_relogin=allow_relogin,
                        sync_metadata=True,
                    )
                async with httpx.AsyncClient(
                    **client_transport_kwargs(proxy),
                    timeout=20,
                    follow_redirects=True,
                    trust_env=False,
                ) as c:
                    r = await c.get(
                        "https://justsimple.chat/api/rate-limit/check",
                        headers={
                            "accept": "*/*",
                            "cookie": cookie_header,
                            "referer": "https://justsimple.chat/chat",
                            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136 Safari/537.36",
                        },
                    )
                data = r.json() if r.is_success else {}
                usage = data.get("usage") or {}
                session = data.get("session") or {}
                guest_ip = data.get("guestIp") or {}
                ok = r.is_success and bool(session.get("id"))
                if r.is_success:
                    ip_rem = guest_ip.get("remaining")
                    ip_lim = guest_ip.get("limit")
                    if proxy and session.get("type") == "regular" and guest_ip.get("allowed") is False:
                        await pool.fail(item["id"], proxy, cooldown=1800, reason="upstream IP daily limit reached")
                    else:
                        await pool.succeed(
                            proxy,
                            ip_remaining=ip_rem if session.get("type") == "regular" else None,
                            ip_limit=ip_lim if session.get("type") == "regular" else None,
                        )
                remaining = usage.get("remaining")
                if session.get("type") == "guest":
                    if guest_ip.get("allowed") is False:
                        remaining = 0
                    elif isinstance(remaining, int) and isinstance(guest_ip.get("remaining"), int):
                        remaining = min(remaining, guest_ip["remaining"])
                item.update(
                    alive=ok,
                    last_check=time.time(),
                    last_error="" if ok else f"HTTP {r.status_code}: {r.text[:160]}",
                    remaining=remaining,
                    limit=usage.get("limit"),
                    reset_at=usage.get("resetAt"),
                    plan=usage.get("plan"),
                    session_type=session.get("type"),
                    guest_ip=data.get("guestIp"),
                )
                if ok:
                    item["failures"] = 0
                    item["transient_failures"] = 0
                else:
                    item["transient_failures"] = 0
                    clerk_sessions.invalidate(item["id"])
                await self.save()
                return item
            except Exception as exc:
                last_exc = exc
                if is_transient_network_error(exc):
                    await pool.fail(item["id"], proxy, reason=str(exc))
                    if attempt < max_attempts:
                        delay = (1.0 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.5)
                        logger.warning(
                            "transient check error for %s (attempt %d/%d): %s; retrying in %.1fs",
                            item.get("email") or item.get("id"),
                            attempt,
                            max_attempts,
                            exc,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                break

        assert last_exc is not None
        if is_transient_network_error(last_exc):
            tf = int(item.get("transient_failures", 0)) + 1
            item["transient_failures"] = tf
            item["last_check"] = time.time()
            item["last_error"] = str(last_exc)
            if not was_alive or tf >= TRANSIENT_FAILURE_THRESHOLD:
                item["alive"] = False
        else:
            clerk_sessions.invalidate(item["id"])
            item["transient_failures"] = 0
            item.update(alive=False, last_check=time.time(), last_error=str(last_exc))
            await pool.fail(item["id"], proxy, reason=str(last_exc))
        await self.save()
        return item

    async def relogin(self, item):
        proxy = await pool.get(item["id"])
        try:
            await clerk_sessions.relogin(item, proxy=proxy)
            await self.save()
        except Exception as exc:
            clerk_sessions.invalidate(item["id"])
            item.update(alive=False, last_check=time.time(), last_error=str(exc))
            await self.save()
            raise
        return await self.check(item, allow_relogin=False)

    async def check_all(self, items=None, concurrency: int | None = None, delay: float | None = None):
        targets = list(self.items if items is None else items)
        if not targets:
            return []
        eff_conc = max(1, int(concurrency if concurrency is not None else os.getenv("CHECK_CONCURRENCY", "2")))
        eff_delay = max(0.0, float(delay if delay is not None else os.getenv("CHECK_DELAY_SECONDS", "0.4")))
        sem = asyncio.Semaphore(eff_conc)
        results = []

        async def _one(index: int, acc):
            async with sem:
                if eff_delay > 0 and index > 0:
                    await asyncio.sleep(eff_delay * random.uniform(0.8, 1.2))
                return await self.check(acc)

        results = await asyncio.gather(*(_one(i, x) for i, x in enumerate(targets)), return_exceptions=True)
        return results

    @staticmethod
    def _needs_urgent_check(item: dict) -> bool:
        if clerk_sessions.needs_proactive_relogin(item):
            return True
        if not item.get("alive", False) or int(item.get("transient_failures", 0)) > 0:
            return True
        if not item.get("last_check") or item.get("remaining") is None:
            return True
        if item.get("remaining") == 0 and _reset_passed(item.get("reset_at")):
            return True
        if item.get("kind") == "registered" and not item.get("clerk_session_expire_at"):
            return True
        return False

    def _pick_next_keep_alive(self, enabled: list[dict], window: float, now: float) -> tuple[dict | None, bool]:
        """Select the single best account to check next and whether it is urgent."""
        # Urgent accounts (not re-checked in the last 60s) go first
        urgent = [
            x
            for x in enabled
            if self._needs_urgent_check(x) and (now - float(x.get("last_check") or 0)) >= 60.0
        ]
        if urgent:
            urgent.sort(key=lambda x: float(x.get("last_check") or 0))
            return urgent[0], True

        # Otherwise check the stalest healthy account once it ages past the keep-alive window
        stalest = min(enabled, key=lambda x: float(x.get("last_check") or 0))
        age = now - float(stalest.get("last_check") or 0)
        if age >= window * 0.9:
            return stalest, False
        return None, False

    async def keep_alive(self):
        """Staggered single-worker background keep-alive loop:
        - On startup, only probes accounts that are unchecked/unhealthy/expiring, spaced gently.
        - In steady state, spreads checks smoothly across KEEP_ALIVE_MINUTES (1 account at a time)
          instead of firing all accounts in one concentrated burst.
        """
        await asyncio.sleep(2)
        startup_targets = [x for x in list(self.items) if x.get("enabled", True) and self._needs_urgent_check(x)]
        for i, acc in enumerate(startup_targets):
            if i > 0:
                await asyncio.sleep(random.uniform(1.5, 2.5))
            if acc not in self.items or not acc.get("enabled", True):
                continue
            try:
                await self.check(acc)
            except Exception as exc:
                logger.warning("startup keep-alive check failed: %s", exc)

        while True:
            enabled = [x for x in list(self.items) if x.get("enabled", True)]
            if not enabled:
                await asyncio.sleep(30)
                continue
            window = max(60.0, float(os.getenv("KEEP_ALIVE_MINUTES", "30")) * 60.0)
            pace = keep_alive_interval_seconds(len(enabled))
            target, is_urgent = self._pick_next_keep_alive(enabled, window, time.time())
            if target is not None:
                try:
                    await self.check(target)
                except Exception as exc:
                    logger.warning("keep-alive check failed: %s", exc)
                sleep_for = min(pace, 4.0) if is_urgent else pace
            else:
                # Nothing due right now; wake up smoothly when the stalest account becomes due
                stalest = min(enabled, key=lambda x: float(x.get("last_check") or 0))
                remaining_wait = (float(stalest.get("last_check") or 0) + window * 0.9) - time.time()
                sleep_for = max(5.0, min(pace, remaining_wait))
            await asyncio.sleep(sleep_for * random.uniform(0.85, 1.15))
