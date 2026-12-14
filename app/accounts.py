from datetime import datetime, timezone
from pathlib import Path
import asyncio, json, os, time, uuid
import httpx
from app.clerk import clerk_sessions
from app.config import ROOT
from app.proxy_pool import pool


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


class AccountManager:
    def __init__(self, path=None):
        self.path=_resolve_path(path or os.getenv("ACCOUNT_FILE", "data/accounts.json")); self.items=[]; self.lock=asyncio.Lock(); self.cursor=0
    async def load(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try: self.items=json.loads(self.path.read_text("utf-8"))
            except (ValueError, OSError): self.items=[]
    async def save(self):
        async with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp=self.path.with_suffix(".tmp"); temp.write_text(json.dumps(self.items, ensure_ascii=False, indent=2), "utf-8"); temp.replace(self.path)
    async def add(self, account):
        account={"id":str(uuid.uuid4()),"enabled":True,"alive":True,"failures":0,"remaining":None,"limit":None,"reset_at":None,"created_at":time.time(),"last_check":0,"last_error":"",**account}
        self.items.append(account); await self.save(); return account
    async def select(self):
        usable=[
            x for x in self.items
            if x.get("enabled",True)
            and x.get("alive",True)
            and (x.get("remaining") != 0 or _reset_passed(x.get("reset_at")))
        ]
        if not usable: raise RuntimeError("no active justsimple.chat account; register or import one in dashboard")
        item=usable[self.cursor%len(usable)]; self.cursor+=1; return item
    async def check(self, item, allow_relogin: bool = True):
        proxy=await pool.get(item["id"])
        try:
            if allow_relogin and clerk_sessions.needs_proactive_relogin(item):
                cookie_header=await clerk_sessions.relogin(item, proxy=proxy)
            else:
                cookie_header,_=await clerk_sessions.get_cookie(item, proxy=proxy, force_refresh=True, allow_relogin=allow_relogin, sync_metadata=True)
            async with httpx.AsyncClient(proxy=proxy, timeout=20, follow_redirects=True, trust_env=False) as c:
                r=await c.get("https://justsimple.chat/api/rate-limit/check", headers={"accept":"*/*","cookie":cookie_header,"referer":"https://justsimple.chat/chat","user-agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136 Safari/537.36"})
            data=r.json() if r.is_success else {}; usage=data.get("usage") or {}; session=data.get("session") or {}; guest_ip=data.get("guestIp") or {}
            ok=r.is_success and bool(session.get("id"))
            remaining=usage.get("remaining")
            if session.get("type") == "guest":
                if guest_ip.get("allowed") is False:
                    remaining=0
                elif isinstance(remaining, int) and isinstance(guest_ip.get("remaining"), int):
                    remaining=min(remaining, guest_ip["remaining"])
            item.update(alive=ok,last_check=time.time(),last_error="" if ok else f"HTTP {r.status_code}: {r.text[:160]}",remaining=remaining,limit=usage.get("limit"),reset_at=usage.get("resetAt"),plan=usage.get("plan"),session_type=session.get("type"),guest_ip=data.get("guestIp"))
            if ok:
                item["failures"]=0
        except Exception as exc:
            clerk_sessions.invalidate(item["id"])
            item.update(alive=False,last_check=time.time(),last_error=str(exc))
            await pool.fail(item["id"],proxy)
        await self.save(); return item
    async def relogin(self, item):
        proxy=await pool.get(item["id"])
        try:
            await clerk_sessions.relogin(item, proxy=proxy)
            await self.save()
        except Exception as exc:
            clerk_sessions.invalidate(item["id"])
            item.update(alive=False,last_check=time.time(),last_error=str(exc))
            await self.save()
            raise
        return await self.check(item, allow_relogin=False)
    async def check_all(self, items=None, concurrency=4):
        targets=list(self.items if items is None else items)
        sem=asyncio.Semaphore(max(1, concurrency))
        async def _one(acc):
            async with sem:
                return await self.check(acc)
        return await asyncio.gather(*(_one(x) for x in targets), return_exceptions=True)
    async def keep_alive(self):
        await asyncio.sleep(1)
        if self.items:
            await self.check_all([x for x in self.items if x.get("enabled",True)])
        while True:
            await asyncio.sleep(max(60,int(os.getenv("KEEP_ALIVE_MINUTES","30"))*60))
            await self.check_all([x for x in self.items if x.get("enabled",True)])
