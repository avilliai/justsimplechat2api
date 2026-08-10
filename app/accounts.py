from pathlib import Path
import asyncio, json, os, time, uuid
import httpx
from app.proxy_pool import pool

class AccountManager:
    def __init__(self, path=None):
        self.path=Path(path or os.getenv("ACCOUNT_FILE", "data/accounts.json")); self.items=[]; self.lock=asyncio.Lock(); self.cursor=0
    async def load(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try: self.items=json.loads(self.path.read_text("utf-8"))
            except (ValueError, OSError): self.items=[]
    async def save(self):
        async with self.lock:
            temp=self.path.with_suffix(".tmp"); temp.write_text(json.dumps(self.items, ensure_ascii=False, indent=2), "utf-8"); temp.replace(self.path)
    async def add(self, account):
        account={"id":str(uuid.uuid4()),"enabled":True,"alive":True,"failures":0,"remaining":None,"limit":None,"reset_at":None,"created_at":time.time(),"last_check":0,"last_error":"",**account}
        self.items.append(account); await self.save(); return account
    async def select(self):
        usable=[x for x in self.items if x.get("enabled",True) and x.get("alive",True) and x.get("remaining") != 0]
        if not usable: raise RuntimeError("no active justsimple.chat account; register or import one in dashboard")
        item=usable[self.cursor%len(usable)]; self.cursor+=1; return item
    async def check(self, item):
        proxy=await pool.get(item["id"])
        try:
            async with httpx.AsyncClient(proxy=proxy, timeout=20, follow_redirects=True, trust_env=False) as c:
                r=await c.get("https://justsimple.chat/api/rate-limit/check", headers={"accept":"*/*","cookie":item["cookie"],"referer":"https://justsimple.chat/chat","user-agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
            data=r.json() if r.is_success else {}; usage=data.get("usage") or {}; session=data.get("session") or {}; ok=r.is_success and bool(session.get("id"))
            item.update(alive=ok,last_check=time.time(),last_error="" if ok else f"HTTP {r.status_code}: {r.text[:160]}",remaining=usage.get("remaining"),limit=usage.get("limit"),reset_at=usage.get("resetAt"),plan=usage.get("plan"),session_type=session.get("type"),guest_ip=data.get("guestIp"))
        except Exception as exc: item.update(alive=False,last_check=time.time(),last_error=str(exc)); await pool.fail(item["id"],proxy)
        await self.save(); return item
    async def keep_alive(self):
        while True:
            await asyncio.sleep(max(60,int(os.getenv("KEEP_ALIVE_MINUTES","30"))*60))
            await asyncio.gather(*(self.check(x) for x in self.items if x.get("enabled",True)), return_exceptions=True)
