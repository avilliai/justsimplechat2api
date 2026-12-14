import asyncio, logging, os, random, re, string, time
import httpx
import requests
from app.clerk import activate_clerk_client, format_cookies
from app.config import load_registration_env
from app.proxy_pool import pool
from app.turnstile import solver
from app.outlook import outlook_pool

load_registration_env()
logger = logging.getLogger(__name__)

class RegistrationManager:
    def __init__(self, accounts): self.accounts=accounts; self.jobs={}; self.tasks={}
    def event(self, job, stage, message, level="info"):
        entry={"time":time.time(),"stage":stage,"level":level,"message":str(message)[:1000]}
        job["logs"]=(job.get("logs",[])+[entry])[-200:]
        getattr(logger, level if level in {"info","warning","error"} else "info")("registration job=%s stage=%s %s",job["id"],stage,message)
    @staticmethod
    def clerk_json(response):
        try: return response.json()
        except ValueError as exc:
            content_type=response.headers.get("content-type","")
            raise RuntimeError(f"invalid Clerk response HTTP {response.status_code} content-type={content_type}: {response.text[:1200]!r}") from exc
    async def email(self):
        worker=os.getenv("WORKER_DOMAIN"); domain=os.getenv("EMAIL_DOMAIN"); password=os.getenv("ADMIN_PASSWORD")
        if not all((worker,domain,password)): raise RuntimeError("temporary email configuration is missing")
        name="".join(random.choices(string.ascii_lowercase,k=8))+str(random.randint(10,999))
        email_proxy=os.getenv("TEMP_EMAIL_PROXY","").strip() or None
        proxies={"http":email_proxy,"https":email_proxy} if email_proxy else None
        def create():
            try:
                r=requests.post(f"https://{worker}/admin/new_address",json={"enablePrefix":True,"name":name,"domain":domain},headers={"x-admin-auth":password,"Content-Type":"application/json"},timeout=20,proxies=proxies)
                r.raise_for_status(); d=r.json(); return d["jwt"],d["address"]
            except requests.RequestException as exc:
                raise RuntimeError(f"temporary mailbox connection failed ({worker}); check DNS or TEMP_EMAIL_PROXY: {exc}") from exc
        return await asyncio.to_thread(create)
    async def code(self,jwt):
        worker=os.getenv("WORKER_DOMAIN"); deadline=time.time()+int(os.getenv("POLL_TIMEOUT","180"))
        email_proxy=os.getenv("TEMP_EMAIL_PROXY","").strip() or None
        proxies={"http":email_proxy,"https":email_proxy} if email_proxy else None
        while time.time()<deadline:
            def fetch():
                return requests.get(f"https://{worker}/api/mails",params={"limit":10,"offset":0},headers={"Authorization":f"Bearer {jwt}","Content-Type":"application/json"},timeout=20,proxies=proxies)
            r=await asyncio.to_thread(fetch)
            if r.ok:
                for mail in r.json().get("results",[]):
                    raw=mail.get("raw",""); match=re.search(r"(?<!\d)(\d{6})(?!\d)",raw)
                    if match:return match.group(1)
            await asyncio.sleep(int(os.getenv("POLL_INTERVAL","3")))
        raise RuntimeError("verification email timeout")
    async def guest(self):
        async with httpx.AsyncClient(follow_redirects=True,timeout=30,trust_env=False) as c:
            r=await c.get("https://justsimple.chat/api/auth/guest?redirectUrl=/chat"); r.raise_for_status(); session=(await c.get("https://justsimple.chat/api/auth/session")).json()
            cookie=format_cookies({ck.name:ck.value for ck in c.cookies.jar if ck.name and ck.value})
        account=await self.accounts.add({"kind":"guest","email":None,"cookie":cookie,"upstream_id":session.get("user",{}).get("id")})
        return await self.accounts.check(account)
    async def registered(self, job):
        self.event(job,"email","allocating Outlook mailbox")
        mailbox=await outlook_pool.allocate(); email=mailbox.address; existing_ids=await outlook_pool.snapshot(mailbox)
        job["current_email"]=email; self.event(job,"email",f"Outlook mailbox allocated: {email}")
        password="A!"+"".join(random.choices(string.ascii_letters+string.digits,k=14)); proxy=await pool.get("register:"+email)
        # Clerk's frontend API. The published key identifies the instance; no secret key is used.
        # Browser Clerk requests use Origin only. Origin + Authorization is explicitly forbidden.
        headers={"Content-Type":"application/x-www-form-urlencoded","Origin":"https://justsimple.chat"}
        params={"_clerk_js_version":"6.33.2"}
        async with httpx.AsyncClient(base_url="https://clerk.justsimple.chat",proxy=proxy,timeout=30,follow_redirects=True,trust_env=False) as c:
            self.event(job,"captcha","requesting Turnstile token")
            token=await solver.solve("https://justsimple.chat/register",os.getenv("TURNSTILE_SITEKEY","0x4AAAAAAAWXJGBD7bONzLBd"),action="signup")
            self.event(job,"captcha","Turnstile token ready")
            self.event(job,"clerk_client","creating Clerk browser client")
            response=await c.post("/v1/client",headers=headers,params=params)
            client_payload=self.clerk_json(response); client=client_payload.get("response",client_payload); client_id=client.get("id")
            if not response.is_success or not client_id: raise RuntimeError(f"Clerk client HTTP {response.status_code}: {client_payload}")
            self.event(job,"clerk_client",f"client created: {client_id}")
            response=await c.post("/v1/client/sign_ups",headers=headers,params=params,data={"email_address":email,"password":password,"captcha_token":token,"captcha_widget_type":"smart"})
            signup_payload=self.clerk_json(response); signup=signup_payload.get("response",signup_payload); sid=signup.get("id")
            if not response.is_success or not sid: raise RuntimeError(f"Clerk sign-up HTTP {response.status_code}: {signup_payload}")
            self.event(job,"signup",f"sign-up created: {sid}")
            response=await c.post(f"/v1/client/sign_ups/{sid}/prepare_verification",headers=headers,params=params,data={"strategy":"email_code"})
            if not response.is_success: raise RuntimeError(f"prepare verification HTTP {response.status_code}: {response.text[:800]}")
            self.event(job,"verification","verification email requested; polling mailbox")
            code=await outlook_pool.wait_code(mailbox,existing_ids)
            self.event(job,"verification","verification code received")
            response=await c.post(f"/v1/client/sign_ups/{sid}/attempt_verification",headers=headers,params=params,data={"strategy":"email_code","code":code})
            done_payload=self.clerk_json(response); done=done_payload.get("response",done_payload)
            if not response.is_success or done.get("status")!="complete": raise RuntimeError(f"Clerk verification HTTP {response.status_code}: {done_payload}")
            self.event(job,"organization","activating Clerk organization and session")
            clerk_sid,clerk_org,_,clerk_exp=await activate_clerk_client(c,session_id=done.get("created_session_id"))
            self.event(job,"organization",f"Clerk session activated: session={clerk_sid}, org={clerk_org}")
            cookie=format_cookies({ck.name:ck.value for ck in c.cookies.jar if ck.name and ck.value})
        account=await self.accounts.add({"kind":"registered","email":email,"password":password,"cookie":cookie,"upstream_id":done.get("created_user_id"),"clerk_session_id":clerk_sid,"clerk_org_id":clerk_org,"clerk_session_expire_at":clerk_exp})
        await self.accounts.check(account)
        self.event(job,"complete",f"account saved: {email}"); return account
    async def start(self,count,kind="registered"):
        job={"id":str(int(time.time()*1000)),"kind":kind,"target":count,"completed":0,"failed":0,"running":True,"errors":[],"logs":[],"created_at":time.time()}; self.jobs[job["id"]]=job; self.event(job,"start",f"registration task started: kind={kind}, target={count}")
        async def run():
            sem=asyncio.Semaphore(int(os.getenv("REGISTER_CONCURRENCY","2")))
            async def one():
                async with sem:
                    try: await (self.guest() if kind=="guest" else self.registered(job)); job["completed"]+=1
                    except Exception as exc:
                        job["failed"]+=1; error=f"{type(exc).__name__}: {exc}"; job["errors"]=(job["errors"]+[error])[-20:]; self.event(job,"failed",error,"error")
            await asyncio.gather(*(one() for _ in range(count))); job["running"]=False; job["finished_at"]=time.time(); self.event(job,"finish",f"task finished: completed={job['completed']}, failed={job['failed']}")
        self.tasks[job["id"]]=asyncio.create_task(run()); return job
