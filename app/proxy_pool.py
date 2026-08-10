from dataclasses import dataclass
import asyncio, os, random, time
import httpx
from app.config import env_bool

class ProxyPoolError(RuntimeError): pass

@dataclass
class ProxyConfig:
    enabled: bool = False
    source_url: str = ""
    protocol: str = "socks5"
    allow_direct: bool = True
    refresh_seconds: float = 3600
    connect_timeout: float = 10

    @classmethod
    def from_env(cls):
        return cls(env_bool("PROXY_POOL_ENABLED", False), os.getenv("PROXY_POOL_SOURCE_URL", ""), os.getenv("PROXY_POOL_PROTOCOL", "socks5"), env_bool("PROXY_POOL_ALLOW_DIRECT", True), float(os.getenv("PROXY_POOL_REFRESH_SECONDS", "3600")), float(os.getenv("PROXY_POOL_CONNECT_TIMEOUT", "10")))

class ProxyPool:
    def __init__(self):
        self.config = ProxyConfig.from_env(); self.proxies=[]; self.bindings={}; self.failed={}; self.last_refresh=0.; self.error=""; self.lock=asyncio.Lock()
    def normalize(self, value):
        if "://" in value: return value
        scheme = "socks5h" if self.config.protocol == "socks5" else self.config.protocol
        return f"{scheme}://{value}"
    async def refresh(self, force=False):
        if not self.config.enabled: return
        if not force and time.time()-self.last_refresh < self.config.refresh_seconds: return
        try:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as c: text=(await c.get(self.config.source_url)).text
            values=[self.normalize(x.strip()) for x in text.replace(",", "\n").splitlines() if x.strip() and not x.lstrip().startswith("#")]
            if not values: raise ProxyPoolError("proxy source returned no entries")
            async with self.lock: self.proxies=list(dict.fromkeys(values)); self.last_refresh=time.time(); self.error=""
        except Exception as exc:
            self.error=str(exc)
            if not self.config.allow_direct: raise ProxyPoolError(str(exc)) from exc
    async def get(self, owner):
        if not self.config.enabled: return None
        await self.refresh()
        async with self.lock:
            current=self.bindings.get(owner)
            if current in self.proxies and self.failed.get(current, 0) < time.time(): return current
            ready=[p for p in self.proxies if self.failed.get(p, 0) < time.time()]
            if ready: self.bindings[owner]=random.choice(ready); return self.bindings[owner]
        if self.config.allow_direct: return None
        raise ProxyPoolError("no usable proxy")
    async def fail(self, owner, proxy):
        if proxy:
            async with self.lock: self.failed[proxy]=time.time()+60; self.bindings.pop(owner, None)
    def status(self):
        return {"enabled":self.config.enabled,"ready":sum(v < time.time() for v in [self.failed.get(p,0) for p in self.proxies]),"total":len(self.proxies),"bindings":len(self.bindings),"last_refresh":self.last_refresh,"error":self.error}

pool = ProxyPool()

