from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit
import asyncio
import json
import logging
import os
import re
import time
import httpx
from app.config import ROOT, env_bool
from app.http_pool import reset_proxy_transports

logger = logging.getLogger(__name__)

VALID_PROTOCOLS = {"http", "https", "socks5", "socks5h"}
VALID_STRATEGIES = {"round_robin", "adaptive", "sticky"}
VALID_MODES = {"manual", "auto", "hybrid"}
VALID_HYBRID_POLICIES = {"manual_first", "merge"}


class ProxyPoolError(RuntimeError):
    pass


def _resolve_path(raw: str | Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else ROOT / p


def _default_scheme(protocol: str) -> str:
    proto = (protocol or "http").strip().lower()
    if proto == "socks5":
        return "socks5h"
    return proto if proto in VALID_PROTOCOLS else "http"


def _infer_feedback_url(source_url: str) -> str:
    if not source_url:
        return ""
    try:
        parsed = urlsplit(source_url)
        if parsed.scheme in ("http", "https") and parsed.netloc and parsed.path.endswith("/proxies.txt"):
            return urlunsplit((parsed.scheme, parsed.netloc, "/api/v1/feedback", "", ""))
    except Exception:
        pass
    return ""


def normalize_proxy(value: str, protocol: str = "http") -> str | None:
    """Parse common proxy formats into a standard httpx-compatible URL.

    Supported formats:
      - http://user:pass@host:port / https://... / socks5://... / socks5h://...
      - host:port:user:pass
      - user:pass@host:port
      - host:port (or [ipv6]:port)
    """
    raw = (value or "").strip()
    if not raw or raw.startswith("#"):
        return None
    scheme = _default_scheme(protocol)

    if "://" in raw:
        candidate = raw
        if candidate.lower().startswith("socks5://"):
            candidate = "socks5h://" + candidate[len("socks5://"):]
    elif "@" in raw:
        candidate = f"{scheme}://{raw}"
    else:
        parts = raw.split(":", 3)
        if len(parts) == 4 and not raw.startswith("[") and parts[1].isdigit():
            host, port_s, user, pwd = parts
            port = int(port_s)
            if not host or not (1 <= port <= 65535):
                return None
            candidate = f"{scheme}://{quote(user, safe='')}:{quote(pwd, safe='')}@{host}:{port}"
        else:
            candidate = f"{scheme}://{raw}"

    try:
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() not in VALID_PROTOCOLS:
            return None
        if not parsed.hostname or parsed.port is None or not (1 <= parsed.port <= 65535):
            return None
    except ValueError:
        return None
    return candidate


def mask_proxy(proxy_url: str) -> str:
    if not proxy_url:
        return ""
    try:
        parsed = urlsplit(proxy_url)
        host = f"[{parsed.hostname}]" if parsed.hostname and ":" in parsed.hostname else (parsed.hostname or "")
        port = f":{parsed.port}" if parsed.port else ""
        if parsed.username is not None or parsed.password is not None:
            return f"{parsed.scheme}://***@{host}{port}"
        return f"{parsed.scheme}://{host}{port}"
    except Exception:
        return "***"


def parse_proxy_lines(text: str, protocol: str = "http") -> tuple[list[str], list[str]]:
    proxies: list[str] = []
    invalid: list[str] = []
    for raw_line in re.split(r"[\r\n,;]+", text or ""):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        norm = normalize_proxy(line, protocol)
        if norm:
            proxies.append(norm)
        else:
            invalid.append(line)
    return list(dict.fromkeys(proxies)), invalid


@dataclass
class ProxyConfig:
    enabled: bool = False
    mode: str = "manual"  # manual | auto | hybrid
    hybrid_policy: str = "manual_first"  # manual_first | merge
    strategy: str = "round_robin"  # round_robin | adaptive | sticky
    file_path: Path = ROOT / "data" / "proxies.txt"
    config_path: Path = ROOT / "data" / "proxy_config.json"
    inline_list: str = ""
    source_url: str = ""
    feedback_url: str = ""
    protocol: str = "http"
    allow_direct: bool = True
    cooldown_seconds: float = 60.0
    refresh_seconds: float = 300.0
    min_ready: int = 3
    connect_timeout: float = 10.0

    @classmethod
    def from_env(cls) -> "ProxyConfig":
        mode = (os.getenv("PROXY_POOL_MODE", "") or "").strip().lower()
        source_url = os.getenv("PROXY_POOL_SOURCE_URL", "").strip()
        file_path = _resolve_path(os.getenv("PROXY_POOL_FILE", "data/proxies.txt"))
        inline_list = os.getenv("PROXY_POOL_LIST", "")
        if mode not in VALID_MODES:
            has_manual = bool(inline_list.strip()) or (file_path.is_file() and bool(file_path.read_text("utf-8", errors="ignore").strip()))
            if has_manual and source_url:
                mode = "hybrid"
            elif source_url and not has_manual:
                mode = "auto"
            else:
                mode = "manual"
        hybrid_policy = (os.getenv("PROXY_POOL_HYBRID_POLICY", "manual_first") or "manual_first").strip().lower()
        if hybrid_policy not in VALID_HYBRID_POLICIES:
            hybrid_policy = "manual_first"
        strategy = (os.getenv("PROXY_POOL_STRATEGY", "round_robin") or "round_robin").strip().lower()
        if strategy not in VALID_STRATEGIES:
            strategy = "round_robin"
        protocol = (os.getenv("PROXY_POOL_PROTOCOL", "http") or "http").strip().lower()
        if protocol not in VALID_PROTOCOLS:
            protocol = "http"
        cfg = cls(
            enabled=env_bool("PROXY_POOL_ENABLED", False),
            mode=mode,
            hybrid_policy=hybrid_policy,
            strategy=strategy,
            file_path=file_path,
            config_path=_resolve_path(os.getenv("PROXY_POOL_CONFIG_FILE", "data/proxy_config.json")),
            inline_list=inline_list,
            source_url=source_url,
            feedback_url=os.getenv("PROXY_POOL_FEEDBACK_URL", "").strip(),
            protocol=protocol,
            allow_direct=env_bool("PROXY_POOL_ALLOW_DIRECT", True),
            cooldown_seconds=max(5.0, float(os.getenv("PROXY_POOL_COOLDOWN_SECONDS", "60"))),
            refresh_seconds=max(30.0, float(os.getenv("PROXY_POOL_REFRESH_SECONDS", "300"))),
            min_ready=max(1, int(os.getenv("PROXY_POOL_MIN_READY", "3"))),
            connect_timeout=max(2.0, float(os.getenv("PROXY_POOL_CONNECT_TIMEOUT", "10"))),
        )
        cfg.load_overrides()
        return cfg

    def load_overrides(self) -> None:
        if not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text("utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("enabled"), bool):
            self.enabled = data["enabled"]
        if isinstance(data.get("mode"), str) and data["mode"].lower() in VALID_MODES:
            self.mode = data["mode"].lower()
        if isinstance(data.get("hybrid_policy"), str) and data["hybrid_policy"].lower() in VALID_HYBRID_POLICIES:
            self.hybrid_policy = data["hybrid_policy"].lower()
        if isinstance(data.get("strategy"), str) and data["strategy"].lower() in VALID_STRATEGIES:
            self.strategy = data["strategy"].lower()
        if isinstance(data.get("protocol"), str) and data["protocol"].lower() in VALID_PROTOCOLS:
            self.protocol = data["protocol"].lower()
        if isinstance(data.get("allow_direct"), bool):
            self.allow_direct = data["allow_direct"]
        if isinstance(data.get("cooldown_seconds"), (int, float)) and data["cooldown_seconds"] >= 5:
            self.cooldown_seconds = float(data["cooldown_seconds"])
        if isinstance(data.get("refresh_seconds"), (int, float)) and data["refresh_seconds"] >= 30:
            self.refresh_seconds = float(data["refresh_seconds"])
        if isinstance(data.get("source_url"), str):
            self.source_url = data["source_url"].strip()
        if isinstance(data.get("feedback_url"), str):
            self.feedback_url = data["feedback_url"].strip()

    def save_overrides(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "enabled": self.enabled,
            "mode": self.mode,
            "hybrid_policy": self.hybrid_policy,
            "strategy": self.strategy,
            "protocol": self.protocol,
            "allow_direct": self.allow_direct,
            "cooldown_seconds": self.cooldown_seconds,
            "refresh_seconds": self.refresh_seconds,
            "source_url": self.source_url,
            "feedback_url": self.feedback_url,
        }
        temp = self.config_path.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", "utf-8")
        temp.replace(self.config_path)


class ProxyPool:
    def __init__(self, config: ProxyConfig | None = None):
        self.config = config or ProxyConfig.from_env()
        self.proxies: list[str] = []
        self.manual_proxies: list[str] = []
        self.auto_proxies: list[str] = []
        self.node_origin: dict[str, str] = {}
        self.bindings: dict[str, str] = {}
        self.failed: dict[str, float] = {}
        self.stats: dict[str, dict[str, Any]] = {}
        self.cursor: int = 0
        self.source_kind: str = "none"
        self.last_refresh: float = 0.0
        self._last_remote_fetch: float = 0.0
        self._file_mtime: float = -1.0
        self.error: str = ""
        self.lock = asyncio.Lock()

    def normalize(self, value: str) -> str | None:
        return normalize_proxy(value, self.config.protocol)

    def _ensure_stat(self, proxy: str) -> dict[str, Any]:
        entry = self.stats.get(proxy)
        if entry is None:
            entry = {
                "hits": 0,
                "ok": 0,
                "fails": 0,
                "consecutive_fails": 0,
                "last_used": 0.0,
                "last_ok": 0.0,
                "last_error": "",
                "latency_ms": None,
                "ip_remaining": None,
                "ip_limit": None,
            }
            self.stats[proxy] = entry
        return entry

    def _node_score(self, proxy: str) -> float:
        st = self._ensure_stat(proxy)
        ok = int(st.get("ok", 0))
        fails = int(st.get("fails", 0))
        consec = int(st.get("consecutive_fails", 0))
        rate = (ok + 2.0) / (ok + fails + 3.0)
        lat = st.get("latency_ms")
        lat_bonus = 25.0 if lat is None else max(0.0, 25.0 * (1.0 - min(float(lat), 6000.0) / 6000.0))
        tier_bonus = 10.0 if self.node_origin.get(proxy) == "manual" else 0.0
        return round(max(0.0, min(100.0, rate * 65.0 + lat_bonus + tier_bonus - consec * 15.0)), 1)

    def _file_changed(self) -> bool:
        try:
            mtime = self.config.file_path.stat().st_mtime if self.config.file_path.is_file() else -1.0
        except OSError:
            mtime = -1.0
        return mtime != self._file_mtime

    def _load_manual_sources(self) -> list[str]:
        combined: list[str] = []
        if self.config.file_path.is_file():
            try:
                text = self.config.file_path.read_text("utf-8-sig")
                self._file_mtime = self.config.file_path.stat().st_mtime
                parsed, invalid = parse_proxy_lines(text, self.config.protocol)
                if invalid:
                    logger.warning("skipped %d invalid proxy entries in %s", len(invalid), self.config.file_path)
                combined.extend(parsed)
            except OSError as exc:
                logger.warning("failed reading proxy file %s: %s", self.config.file_path, exc)
        else:
            self._file_mtime = -1.0

        if self.config.inline_list.strip():
            parsed, _ = parse_proxy_lines(self.config.inline_list, self.config.protocol)
            combined.extend(parsed)
        return list(dict.fromkeys(combined))

    async def _fetch_remote_source(self) -> tuple[list[str], str]:
        if not self.config.source_url:
            return [], "PROXY_POOL_SOURCE_URL is empty"
        try:
            is_local = urlsplit(self.config.source_url).hostname in {"127.0.0.1", "localhost", "::1"}
            async with httpx.AsyncClient(timeout=20, follow_redirects=True, trust_env=not is_local) as c:
                resp = await c.get(self.config.source_url)
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").lower()
                if "json" in ctype:
                    data = resp.json()
                    rows = data.get("proxies") if isinstance(data, dict) else data
                    urls = []
                    for row in (rows or []):
                        raw = row.get("url") if isinstance(row, dict) else str(row)
                        norm = normalize_proxy(raw, self.config.protocol)
                        if norm:
                            urls.append(norm)
                    values = list(dict.fromkeys(urls))
                else:
                    values, _ = parse_proxy_lines(resp.text, self.config.protocol)
            self._last_remote_fetch = time.time()
            if not values:
                return [], "remote proxy source returned no valid entries"
            return values, ""
        except Exception as exc:
            self._last_remote_fetch = time.time()
            return [], str(exc)

    async def refresh(self, force: bool = False) -> None:
        if not self.config.enabled and not force:
            return
        now = time.time()
        mode = self.config.mode
        file_changed = self._file_changed() if mode in ("manual", "hybrid") else False
        remote_due = mode in ("auto", "hybrid") and (
            force
            or not self.auto_proxies
            or (now - self._last_remote_fetch >= self.config.refresh_seconds)
        )
        if not force and not file_changed and not remote_due and self.proxies:
            return

        manual_vals = self._load_manual_sources() if mode in ("manual", "hybrid") else []
        auto_vals = list(self.auto_proxies)
        remote_err = ""
        if mode in ("auto", "hybrid") and remote_due:
            fetched, remote_err = await self._fetch_remote_source()
            if fetched:
                auto_vals = fetched
            elif force and not fetched:
                auto_vals = []
        elif mode == "manual":
            auto_vals = []

        origins: dict[str, str] = {}
        merged: list[str] = []
        for p in manual_vals:
            origins[p] = "manual"
            merged.append(p)
        for p in auto_vals:
            if p not in origins:
                origins[p] = "auto"
                merged.append(p)

        kinds = []
        if manual_vals:
            kinds.append("manual")
        if auto_vals:
            kinds.append("auto")

        err_msg = ""
        if not merged and self.config.enabled:
            err_msg = remote_err or f"no proxies loaded (mode={mode})"
        elif remote_err and mode in ("auto", "hybrid"):
            err_msg = f"remote feed error: {remote_err}"

        async with self.lock:
            self.manual_proxies = manual_vals
            self.auto_proxies = auto_vals
            self.proxies = merged
            self.node_origin = origins
            self.source_kind = "+".join(kinds) if kinds else "none"
            self.last_refresh = time.time()
            self.error = err_msg
            valid_set = set(self.proxies)
            self.bindings = {k: v for k, v in self.bindings.items() if v in valid_set}
            self.failed = {k: v for k, v in self.failed.items() if k in valid_set}
            self.stats = {k: v for k, v in self.stats.items() if k in valid_set}
            for p in self.proxies:
                self._ensure_stat(p)

        if not merged and self.config.enabled and not self.config.allow_direct and remote_err:
            raise ProxyPoolError(remote_err)

    def _pick_from_pool(self, candidates: list[str], now: float, exclude: set[str]) -> str | None:
        ready = [p for p in candidates if p not in exclude and self.failed.get(p, 0.0) <= now]
        if not ready:
            return None
        if self.config.strategy == "adaptive":
            ready.sort(key=lambda p: (-self._node_score(p), self._ensure_stat(p).get("hits", 0)))
            top = ready[:max(3, min(len(ready), max(5, len(ready) // 2)))]
            chosen = top[self.cursor % len(top)]
            self.cursor = (self.cursor + 1) % max(1, len(top))
            return chosen
        # Strict round-robin over candidates skipping excluded/cooling nodes
        total = len(candidates)
        for _ in range(total):
            idx = self.cursor % total
            self.cursor = (idx + 1) % total
            cand = candidates[idx]
            if cand not in exclude and self.failed.get(cand, 0.0) <= now:
                return cand
        return ready[0]

    async def get(self, owner: str | None = None, exclude: set[str] | None = None) -> str | None:
        if not self.config.enabled:
            return None
        await self.refresh()
        now = time.time()
        excl = exclude or set()

        # Early refresh when dynamic pool runs low on ready nodes (throttled to every 30s)
        if self.config.mode in ("auto", "hybrid") and (now - self._last_remote_fetch >= 30.0):
            ready_auto = sum(1 for p in self.auto_proxies if self.failed.get(p, 0.0) <= now)
            if ready_auto < self.config.min_ready:
                await self.refresh(force=True)
                now = time.time()

        async with self.lock:
            if self.config.mode == "hybrid" and self.config.hybrid_policy == "manual_first":
                tier_lists = [self.manual_proxies, self.auto_proxies]
            else:
                tier_lists = [self.proxies]

            chosen: str | None = None
            if self.config.strategy == "sticky" and owner:
                current = self.bindings.get(owner)
                if current and current in self.proxies and current not in excl and self.failed.get(current, 0.0) <= now:
                    chosen = current
                else:
                    for bucket in tier_lists:
                        chosen = self._pick_from_pool(bucket, now, excl)
                        if chosen:
                            self.bindings[owner] = chosen
                            break
            else:
                for bucket in tier_lists:
                    chosen = self._pick_from_pool(bucket, now, excl)
                    if chosen:
                        break

            if chosen:
                st = self._ensure_stat(chosen)
                st["hits"] += 1
                st["last_used"] = now
                return chosen

        if self.config.allow_direct:
            return None
        raise ProxyPoolError("no usable proxy available")

    def _emit_feedback(self, proxy: str, ok: bool, latency_ms: int | None = None, reason: str = "") -> None:
        if self.node_origin.get(proxy) != "auto":
            return
        fb_url = self.config.feedback_url or _infer_feedback_url(self.config.source_url)
        if not fb_url:
            return

        async def _send():
            try:
                is_local = urlsplit(fb_url).hostname in {"127.0.0.1", "localhost", "::1"}
                async with httpx.AsyncClient(timeout=4, trust_env=not is_local) as c:
                    await c.post(
                        fb_url,
                        json={"proxy": proxy, "ok": ok, "target": "justsimple", "latency_ms": latency_ms, "reason": reason[:150]},
                    )
            except Exception:
                pass

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_send())
        except RuntimeError:
            pass

    async def succeed(
        self,
        proxy: str | None,
        ip_remaining: int | None = None,
        ip_limit: int | None = None,
        latency_ms: int | None = None,
    ) -> None:
        if not proxy:
            return
        now = time.time()
        async with self.lock:
            if proxy in self.proxies:
                self.failed.pop(proxy, None)
                st = self._ensure_stat(proxy)
                st["ok"] += 1
                st["consecutive_fails"] = 0
                st["last_ok"] = now
                st["last_error"] = ""
                if ip_remaining is not None:
                    st["ip_remaining"] = ip_remaining
                if ip_limit is not None:
                    st["ip_limit"] = ip_limit
                if latency_ms is not None:
                    st["latency_ms"] = latency_ms
        self._emit_feedback(proxy, ok=True, latency_ms=latency_ms)

    async def fail(
        self,
        owner: str | None,
        proxy: str | None,
        cooldown: float | None = None,
        reason: str = "",
    ) -> None:
        if not proxy:
            return
        async with self.lock:
            st = self._ensure_stat(proxy)
            st["fails"] += 1
            st["consecutive_fails"] = int(st.get("consecutive_fails", 0)) + 1
            # Progressive backoff cooldown for repeated failures on the same node
            base_cd = float(cooldown if cooldown is not None else self.config.cooldown_seconds)
            eff_cd = max(5.0, min(3600.0, base_cd * (2 ** min(st["consecutive_fails"] - 1, 3)))) if cooldown is None else max(5.0, base_cd)
            self.failed[proxy] = time.time() + eff_cd
            if owner:
                self.bindings.pop(owner, None)
            if reason:
                st["last_error"] = str(reason)[:240]
        self._emit_feedback(proxy, ok=False, reason=reason)

    async def keep_alive(self) -> None:
        """Periodically refresh dynamic remote proxy feeds in auto/hybrid modes."""
        while True:
            await asyncio.sleep(max(30.0, min(self.config.refresh_seconds, 300.0)))
            if self.config.enabled and self.config.mode in ("auto", "hybrid"):
                try:
                    await self.refresh(force=False)
                except Exception as exc:
                    logger.warning("background proxy pool refresh failed: %s", exc)

    async def save_custom_list(self, text: str) -> dict[str, Any]:
        parsed, invalid = parse_proxy_lines(text, self.config.protocol)
        self.config.file_path.parent.mkdir(parents=True, exist_ok=True)
        cleaned_lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
        temp = self.config.file_path.with_suffix(".tmp")
        temp.write_text(("\n".join(cleaned_lines) + ("\n" if cleaned_lines else "")), "utf-8")
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        temp.replace(self.config.file_path)
        self._file_mtime = -1.0
        if parsed and self.config.mode == "auto":
            self.config.mode = "hybrid" if self.config.source_url else "manual"
            self.config.save_overrides()
        await reset_proxy_transports()
        await self.refresh(force=True)
        return {
            "saved": len(parsed),
            "invalid": invalid[:20],
            "invalid_count": len(invalid),
            "status": self.status(),
        }

    async def update_config(
        self,
        *,
        enabled: bool | None = None,
        mode: str | None = None,
        hybrid_policy: str | None = None,
        strategy: str | None = None,
        protocol: str | None = None,
        allow_direct: bool | None = None,
        cooldown_seconds: float | None = None,
        refresh_seconds: float | None = None,
        source_url: str | None = None,
        feedback_url: str | None = None,
    ) -> dict[str, Any]:
        proto_changed = False
        if enabled is not None:
            self.config.enabled = bool(enabled)
        if mode is not None:
            m = mode.strip().lower()
            if m not in VALID_MODES:
                raise ValueError(f"mode must be one of {sorted(VALID_MODES)}")
            self.config.mode = m
        if hybrid_policy is not None:
            hp = hybrid_policy.strip().lower()
            if hp not in VALID_HYBRID_POLICIES:
                raise ValueError(f"hybrid_policy must be one of {sorted(VALID_HYBRID_POLICIES)}")
            self.config.hybrid_policy = hp
        if strategy is not None:
            s = strategy.strip().lower()
            if s not in VALID_STRATEGIES:
                raise ValueError(f"strategy must be one of {sorted(VALID_STRATEGIES)}")
            self.config.strategy = s
        if protocol is not None:
            p = protocol.strip().lower()
            if p not in VALID_PROTOCOLS:
                raise ValueError(f"protocol must be one of {sorted(VALID_PROTOCOLS)}")
            if p != self.config.protocol:
                proto_changed = True
                self.config.protocol = p
        if allow_direct is not None:
            self.config.allow_direct = bool(allow_direct)
        if cooldown_seconds is not None:
            self.config.cooldown_seconds = max(5.0, float(cooldown_seconds))
        if refresh_seconds is not None:
            self.config.refresh_seconds = max(30.0, float(refresh_seconds))
        if source_url is not None:
            self.config.source_url = source_url.strip()
        if feedback_url is not None:
            self.config.feedback_url = feedback_url.strip()

        self.config.save_overrides()
        if proto_changed:
            self._file_mtime = -1.0
            await reset_proxy_transports()
        await self.refresh(force=True)
        return self.status()

    async def test_all(self, concurrency: int | None = None, cookie_header: str = "") -> list[dict[str, Any]]:
        await self.refresh(force=True)
        targets = list(self.proxies)
        if not targets:
            return []
        eff_conc = concurrency if concurrency is not None else min(40, max(10, len(targets) // 3))
        sem = asyncio.Semaphore(max(1, eff_conc))
        authenticated = bool(cookie_header)

        async def _probe(proxy_url: str) -> dict[str, Any]:
            async with sem:
                started = time.perf_counter()
                try:
                    headers = {
                        "accept": "*/*",
                        "referer": "https://justsimple.chat/chat",
                        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136 Safari/537.36",
                    }
                    if cookie_header:
                        headers["cookie"] = cookie_header
                    async with httpx.AsyncClient(
                        proxy=proxy_url,
                        timeout=self.config.connect_timeout,
                        follow_redirects=True,
                        trust_env=False,
                    ) as c:
                        r = await c.get(
                            "https://justsimple.chat/api/rate-limit/check",
                            headers=headers,
                        )
                    latency = round((time.perf_counter() - started) * 1000)
                    data = r.json() if r.is_success else {}
                    guest_ip = data.get("guestIp") or {}
                    session = data.get("session") or {}
                    is_regular = session.get("type") == "regular"
                    ok = r.is_success
                    ip_rem = guest_ip.get("remaining")
                    ip_lim = guest_ip.get("limit")
                    ip_allowed = guest_ip.get("allowed", True)
                    err_msg = "" if ok else f"HTTP {r.status_code}"
                    if ok and is_regular and ip_allowed is False:
                        err_msg = "IP daily limit reached"
                        await self.fail(None, proxy_url, cooldown=1800, reason=err_msg)
                    elif ok:
                        await self.succeed(proxy_url, ip_remaining=ip_rem, ip_limit=ip_lim, latency_ms=latency)
                    else:
                        await self.fail(None, proxy_url, reason=err_msg)
                    async with self.lock:
                        st = self._ensure_stat(proxy_url)
                        st["latency_ms"] = latency
                        st["ip_remaining"] = ip_rem
                        st["ip_limit"] = ip_lim
                    return {
                        "proxy": mask_proxy(proxy_url),
                        "origin": self.node_origin.get(proxy_url, "manual"),
                        "ok": ok and (not is_regular or ip_allowed is not False),
                        "authenticated": is_regular or authenticated,
                        "latency_ms": latency,
                        "ip_remaining": ip_rem,
                        "ip_limit": ip_lim,
                        "error": err_msg,
                    }
                except Exception as exc:
                    latency = round((time.perf_counter() - started) * 1000)
                    err_msg = str(exc)[:200]
                    await self.fail(None, proxy_url, reason=err_msg)
                    async with self.lock:
                        st = self._ensure_stat(proxy_url)
                        st["latency_ms"] = latency
                    return {
                        "proxy": mask_proxy(proxy_url),
                        "origin": self.node_origin.get(proxy_url, "manual"),
                        "ok": False,
                        "authenticated": authenticated,
                        "latency_ms": latency,
                        "ip_remaining": None,
                        "ip_limit": None,
                        "error": err_msg,
                    }

        return list(await asyncio.gather(*(_probe(p) for p in targets)))

    def nodes(self) -> list[dict[str, Any]]:
        now = time.time()
        result = []
        for p in self.proxies:
            st = self._ensure_stat(p)
            cd_until = self.failed.get(p, 0.0)
            cd_rem = max(0, round(cd_until - now)) if cd_until > now else 0
            result.append({
                "proxy": mask_proxy(p),
                "origin": self.node_origin.get(p, "manual"),
                "score": self._node_score(p),
                "ready": cd_rem == 0,
                "cooldown_remaining": cd_rem,
                "hits": st["hits"],
                "ok": st["ok"],
                "fails": st["fails"],
                "last_used": st["last_used"],
                "last_ok": st["last_ok"],
                "last_error": st["last_error"],
                "latency_ms": st["latency_ms"],
                "ip_remaining": st["ip_remaining"],
                "ip_limit": st["ip_limit"],
            })
        return result

    def status(self) -> dict[str, Any]:
        now = time.time()
        ready = sum(1 for p in self.proxies if self.failed.get(p, 0.0) <= now)
        manual_ready = sum(1 for p in self.manual_proxies if self.failed.get(p, 0.0) <= now)
        auto_ready = sum(1 for p in self.auto_proxies if self.failed.get(p, 0.0) <= now)
        return {
            "enabled": self.config.enabled,
            "mode": self.config.mode,
            "hybrid_policy": self.config.hybrid_policy,
            "strategy": self.config.strategy,
            "protocol": self.config.protocol,
            "allow_direct": self.config.allow_direct,
            "cooldown_seconds": self.config.cooldown_seconds,
            "refresh_seconds": self.config.refresh_seconds,
            "source_kind": self.source_kind,
            "source_url": self.config.source_url,
            "feedback_url": self.config.feedback_url,
            "file_path": str(self.config.file_path.name),
            "ready": ready,
            "total": len(self.proxies),
            "manual_ready": manual_ready,
            "manual_total": len(self.manual_proxies),
            "auto_ready": auto_ready,
            "auto_total": len(self.auto_proxies),
            "bindings": len(self.bindings),
            "last_refresh": self.last_refresh,
            "error": self.error,
        }


pool = ProxyPool()
