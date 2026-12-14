import asyncio
import logging
import os
from pathlib import Path
import time
from urllib.parse import urljoin

import httpx

from app.config import env_bool

logger = logging.getLogger(__name__)


class TurnstileSolverError(RuntimeError):
    pass


class TurnstileSolver:
    def __init__(self):
        self.base_url = os.getenv("TURNSTILE_SOLVER_URL", "https://turnstilesolver.apollodorus.ccwu.cc/").rstrip("/") + "/"
        self.enabled = env_bool("TURNSTILE_SOLVER_ENABLED", True)
        self.timeout = float(os.getenv("TURNSTILE_SOLVER_TIMEOUT", "120"))
        self.poll_interval = float(os.getenv("TURNSTILE_SOLVER_POLL_INTERVAL", "2"))
        self.keepalive_seconds = max(30, int(os.getenv("TURNSTILE_SOLVER_KEEPALIVE_SECONDS", "300")))
        self.local_url = os.getenv("TURNSTILE_LOCAL_URL", "http://127.0.0.1:5072/").rstrip("/") + "/"
        self.local_path = Path(os.getenv("TURNSTILE_LOCAL_PATH", r"C:\Users\Administrator\PycharmProjects\Turnstile-Solver-NEW"))
        self.local_enabled = env_bool("TURNSTILE_LOCAL_ENABLED", True)
        self.local_preferred = env_bool("TURNSTILE_LOCAL_PREFERRED", True)
        self.local_headless = env_bool("TURNSTILE_LOCAL_HEADLESS", False)
        self.local_process = None
        self.active_url = self.base_url
        self.last_check = 0.0
        self.last_success = 0.0
        self.last_error = ""

    async def _get(self, path, params=None, base_url=None):
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, trust_env=False) as client:
            response = await client.get(urljoin(base_url or self.active_url, path.lstrip("/")), params=params)
            response.raise_for_status()
            try:
                return response.json()
            except ValueError as exc:
                raise TurnstileSolverError(f"solver returned non-JSON response: {response.text[:300]!r}") from exc

    async def _ping(self, base_url):
        async with httpx.AsyncClient(timeout=10, follow_redirects=True, trust_env=False) as client:
            response = await client.get(base_url)
            response.raise_for_status()
        return True

    async def start_local(self):
        if not self.local_enabled:
            return False
        try:
            return await self._ping(self.local_url)
        except Exception:
            pass
        python = self.local_path / ".venv" / "Scripts" / "python.exe"
        api = self.local_path / "api.py"
        if not python.exists() or not api.exists():
            self.last_error = f"local solver is not installed: {python}"
            return False
        args = [str(python), str(api), "--host", "127.0.0.1", "--port", "5072", "--browser_type", "chromium"]
        if not self.local_headless:
            args.append("--no-headless")
        self.local_process = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(self.local_path), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        )
        for _ in range(30):
            await asyncio.sleep(1)
            if self.local_process.returncode is not None:
                self.last_error = f"local solver exited with code {self.local_process.returncode}"
                return False
            try:
                return await self._ping(self.local_url)
            except Exception:
                continue
        self.last_error = "local solver did not become ready"
        return False

    async def stop_local(self):
        if self.local_process and self.local_process.returncode is None:
            self.local_process.terminate()
            try:
                await asyncio.wait_for(self.local_process.wait(), 10)
            except asyncio.TimeoutError:
                self.local_process.kill()
        self.local_process = None

    async def check(self):
        self.last_check = time.time()
        if not self.enabled:
            self.last_error = "disabled"
            return False
        candidates = ([self.local_url, self.base_url] if self.local_preferred else [self.base_url, self.local_url]) if self.local_enabled else [self.base_url]
        errors=[]
        for candidate in candidates:
            try:
                await self._ping(candidate); self.active_url=candidate; break
            except Exception as exc: errors.append(f"{candidate}: {exc}")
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
                logger.warning("turnstile solver health check failed: %s", self.last_error)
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
            raise TurnstileSolverError("turnstile solver is disabled")
        params = {"url": page_url, "sitekey": sitekey}
        if action:
            params["action"] = action
        if cdata:
            params["cdata"] = cdata
        if self.local_enabled and self.local_preferred and self.active_url != self.local_url:
            if await self.start_local():
                self.active_url = self.local_url
            else:
                self.active_url = self.base_url
                logger.warning("local turnstile solver unavailable, using remote: %s", self.last_error)
        candidates = [self.active_url]
        alternate = self.base_url if self.active_url == self.local_url else self.local_url
        if alternate not in candidates and (alternate != self.local_url or self.local_enabled):
            candidates.append(alternate)
        errors=[]
        for candidate in candidates:
            try:
                token = await self._solve_on(candidate, params)
                self.active_url = candidate
                return token
            except Exception as exc:
                errors.append(f"{candidate}: {exc}")
                logger.warning("turnstile solve failed via %s: %s", candidate, exc)
        self.last_error = "; ".join(errors)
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
        return {"enabled": self.enabled, "url": self.active_url, "remote_url": self.base_url, "local_url": self.local_url, "local_enabled": self.local_enabled, "local_headless": self.local_headless, "healthy": bool(self.last_success and not self.last_error), "last_check": self.last_check, "last_success": self.last_success, "error": self.last_error}


solver = TurnstileSolver()
