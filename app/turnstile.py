import asyncio
import logging
import os
import time
from urllib.parse import urljoin

import httpx

from app.config import env_bool

logger = logging.getLogger(__name__)


class TurnstileSolverError(RuntimeError):
    pass


class TurnstileSolverUnavailableError(TurnstileSolverError):
    """Raised when no running local or configured remote Turnstile solver is reachable,
    signaling that verification should be handed over to the user.
    """


class TurnstileSolver:
    def __init__(self):
        raw_url = os.getenv("TURNSTILE_SOLVER_URL", "").strip()
        self.base_url = (raw_url.rstrip("/") + "/") if raw_url else ""
        self.enabled = env_bool("TURNSTILE_SOLVER_ENABLED", True)
        self.timeout = float(os.getenv("TURNSTILE_SOLVER_TIMEOUT", "120"))
        self.poll_interval = float(os.getenv("TURNSTILE_SOLVER_POLL_INTERVAL", "2"))
        self.keepalive_seconds = max(30, int(os.getenv("TURNSTILE_SOLVER_KEEPALIVE_SECONDS", "300")))
        raw_local = os.getenv("TURNSTILE_LOCAL_URL", "http://127.0.0.1:5072/").strip()
        self.local_url = (raw_local.rstrip("/") + "/") if raw_local else ""
        self.local_enabled = env_bool("TURNSTILE_LOCAL_ENABLED", True)
        self.local_preferred = env_bool("TURNSTILE_LOCAL_PREFERRED", True)
        self.active_url = self.local_url if (self.local_enabled and self.local_preferred and self.local_url) else self.base_url
        self.last_check = 0.0
        self.last_success = 0.0
        self.last_error = ""

    def _candidates(self):
        ordered = (
            [self.local_url, self.base_url] if self.local_preferred else [self.base_url, self.local_url]
        ) if self.local_enabled else [self.base_url]
        return [u for u in dict.fromkeys(ordered) if u]

    async def _get(self, path, params=None, base_url=None):
        target = base_url or self.active_url
        if not target:
            raise TurnstileSolverUnavailableError("turnstile solver URL is not configured")
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, trust_env=False) as client:
            response = await client.get(urljoin(target, path.lstrip("/")), params=params)
            response.raise_for_status()
            try:
                return response.json()
            except ValueError as exc:
                raise TurnstileSolverError(f"solver returned non-JSON response: {response.text[:300]!r}") from exc

    async def _ping(self, base_url):
        async with httpx.AsyncClient(timeout=3, follow_redirects=True, trust_env=False) as client:
            response = await client.get(base_url)
            response.raise_for_status()
        return True

    async def check(self):
        self.last_check = time.time()
        if not self.enabled:
            self.last_error = "disabled"
            return False
        candidates = self._candidates()
        if not candidates:
            self.last_error = "no turnstile solver URL configured"
            return False
        errors = []
        for candidate in candidates:
            try:
                await self._ping(candidate)
                self.active_url = candidate
                break
            except Exception as exc:
                errors.append(f"{candidate}: {exc}")
        else:
            self.last_error = "; ".join(errors)
            return False
        self.last_success = time.time()
        self.last_error = ""
        return True

    async def keep_alive(self):
        while True:
            ok = await self.check()
            if not ok:
                logger.info("turnstile solver unavailable (will fall back to manual user verification): %s", self.last_error)
            await asyncio.sleep(self.keepalive_seconds)

    @staticmethod
    def _token(data):
        for key in ("token", "response", "solution", "captchaToken", "cf-turnstile-response"):
            value = data.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict):
                nested = TurnstileSolver._token(value)
                if nested:
                    return nested
        return None

    async def solve(self, page_url, sitekey, action=None, cdata=None):
        if not self.enabled:
            raise TurnstileSolverUnavailableError("turnstile solver is disabled")
        candidates = self._candidates()
        if not candidates:
            self.last_error = "no turnstile solver URL configured"
            raise TurnstileSolverUnavailableError(self.last_error)

        params = {"url": page_url, "sitekey": sitekey}
        if action:
            params["action"] = action
        if cdata:
            params["cdata"] = cdata

        errors = []
        reachable_any = False
        for candidate in candidates:
            try:
                token = await self._solve_on(candidate, params)
                self.active_url = candidate
                return token
            except httpx.HTTPError as exc:
                errors.append(f"{candidate}: {exc}")
                logger.warning("turnstile solver unreachable via %s: %s", candidate, exc)
            except TurnstileSolverUnavailableError as exc:
                errors.append(f"{candidate}: {exc}")
            except Exception as exc:
                reachable_any = True
                errors.append(f"{candidate}: {exc}")
                logger.warning("turnstile solve failed via %s: %s", candidate, exc)

        self.last_error = "; ".join(errors)
        if not reachable_any:
            raise TurnstileSolverUnavailableError(self.last_error)
        raise TurnstileSolverError(self.last_error)

    async def _solve_on(self, base_url, params):
        created = await self._get("turnstile", params, base_url)
        if created.get("errorId"):
            raise TurnstileSolverError(created.get("errorDescription") or str(created))
        token = self._token(created)
        if token:
            return token
        task_id = created.get("id") or created.get("taskId") or created.get("task_id")
        if not task_id:
            raise TurnstileSolverError(f"solver did not return a task id: {created}")
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            result = await self._get("result", {"id": task_id}, base_url)
            if result.get("errorId"):
                raise TurnstileSolverError(result.get("errorDescription") or str(result))
            token = self._token(result)
            if token:
                self.last_success = time.time()
                self.last_error = ""
                return token
            status = str(result.get("status", "")).lower()
            if status in {"failed", "error"}:
                raise TurnstileSolverError(result.get("errorDescription") or f"task {task_id} failed")
            await asyncio.sleep(self.poll_interval)
        raise TurnstileSolverError(f"solver task {task_id} timed out after {self.timeout:g}s")

    def status(self):
        healthy = bool(self.last_success and not self.last_error)
        return {
            "enabled": self.enabled,
            "url": self.active_url,
            "remote_url": self.base_url,
            "local_url": self.local_url,
            "local_enabled": self.local_enabled,
            "auto_launch": False,
            "manual_fallback": not self.enabled or not healthy,
            "healthy": healthy,
            "last_check": self.last_check,
            "last_success": self.last_success,
            "error": self.last_error,
        }


solver = TurnstileSolver()
