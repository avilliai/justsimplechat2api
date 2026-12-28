import asyncio, logging, os, random, re, string, time, uuid
import httpx
import requests
from app.clerk import activate_clerk_client, format_cookies
from app.config import load_registration_env
from app.proxy_pool import pool
from app.turnstile import TurnstileSolverUnavailableError, solver
from app.outlook import OutlookUnusableError, outlook_pool
from app.worker_mail import worker_mail

load_registration_env()
logger = logging.getLogger(__name__)


def _is_email_taken_error(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    for err in payload.get("errors") or []:
        if not isinstance(err, dict):
            continue
        code = str(err.get("code", "")).lower()
        msg = f"{err.get('message', '')} {err.get('long_message', '')}".lower()
        if code == "form_identifier_exists" or any(k in msg for k in ("already exists", "is taken", "already taken")):
            return True
    return False


class RegistrationManager:
    def __init__(self, accounts):
        self.accounts = accounts
        self.jobs = {}
        self.tasks = {}
        self.pending_captchas = {}

    def event(self, job, stage, message, level="info"):
        entry = {"time": time.time(), "stage": stage, "level": level, "message": str(message)[:1000]}
        job["logs"] = (job.get("logs", []) + [entry])[-200:]
        getattr(logger, level if level in {"info", "warning", "error"} else "info")(
            "registration job=%s stage=%s %s", job["id"], stage, message
        )

    @staticmethod
    def clerk_json(response):
        try:
            return response.json()
        except ValueError as exc:
            content_type = response.headers.get("content-type", "")
            raise RuntimeError(
                f"invalid Clerk response HTTP {response.status_code} content-type={content_type}: {response.text[:1200]!r}"
            ) from exc

    async def request_manual_captcha(self, job, email, page_url, sitekey, action, reason):
        token_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        info = {
            "token_id": token_id,
            "job_id": job["id"],
            "email": email,
            "page_url": page_url,
            "sitekey": sitekey,
            "action": action,
            "reason": reason,
            "created_at": time.time(),
        }
        self.pending_captchas[token_id] = {"future": future, "info": info}
        job.setdefault("pending_captchas", []).append(info)
        self.event(
            job,
            "captcha",
            f"未检测到运行中的本地/远程 Turnstile Solver（{reason}），已转交用户在控制台手动提交验证 token（邮箱: {email}）",
            "warning",
        )
        timeout = max(30.0, float(os.getenv("MANUAL_CAPTCHA_TIMEOUT", "600")))
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"manual captcha verification timed out after {int(timeout)}s") from exc
        finally:
            self.pending_captchas.pop(token_id, None)
            job["pending_captchas"] = [x for x in job.get("pending_captchas", []) if x.get("token_id") != token_id]

    def submit_captcha(self, job_id: str, token_id: str, token: str = "", cancel: bool = False):
        entry = self.pending_captchas.get(token_id)
        if not entry or entry["info"].get("job_id") != job_id:
            raise KeyError("pending captcha task not found or already resolved")
        future = entry["future"]
        if future.done():
            raise KeyError("pending captcha task already resolved")
        if cancel:
            future.set_exception(RuntimeError("manual captcha cancelled by user"))
            return {"status": "cancelled", "token_id": token_id}
        cleaned = (token or "").strip()
        if not cleaned:
            raise ValueError("captcha token cannot be empty")
        future.set_result(cleaned)
        return {"status": "submitted", "token_id": token_id}

    async def email(self, email_domain=None):
        return await worker_mail.create_email(email_domain=email_domain)

    async def code(self, jwt, existing_ids=None):
        return await worker_mail.wait_code(jwt, existing_ids=existing_ids)

    async def guest(self):
        async with httpx.AsyncClient(follow_redirects=True, timeout=30, trust_env=False) as c:
            r = await c.get("https://justsimple.chat/api/auth/guest?redirectUrl=/chat")
            r.raise_for_status()
            session = (await c.get("https://justsimple.chat/api/auth/session")).json()
            cookie = format_cookies({ck.name: ck.value for ck in c.cookies.jar if ck.name and ck.value})
        account = await self.accounts.add({"kind": "guest", "email": None, "cookie": cookie, "upstream_id": session.get("user", {}).get("id")})
        return await self.accounts.check(account)

    async def registered(self, job, email_mode="outlook", email_domain=None):
        email_mode=(email_mode or "outlook").strip().lower()
        if email_mode not in {"outlook","worker"}: raise RuntimeError("email_mode must be outlook or worker")
        mailbox=None; jwt=None
        if email_mode == "outlook":
            self.event(job, "email", "allocating Outlook mailbox")
            mailbox=await outlook_pool.allocate(); email=mailbox.address
        else:
            self.event(job, "email", "creating Cloudflare Worker mailbox")
            jwt,email=await self.email(email_domain=email_domain)
        marked_used = False
        job["current_email"] = email
        self.event(job, "email", f"{email_mode} mailbox ready: {email}")
        try:
            existing_ids = await outlook_pool.snapshot(mailbox) if mailbox else None
            password = "A!" + "".join(random.choices(string.ascii_letters + string.digits, k=14))
            # Clerk's frontend API. Browser Clerk requests use Origin only. Origin + Authorization is forbidden.
            headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://justsimple.chat"}
            params = {"_clerk_js_version": "6.33.2"}
            page_url = "https://justsimple.chat/register"
            sitekey = os.getenv("TURNSTILE_SITEKEY", "0x4AAAAAAAWXJGBD7bONzLBd")

            self.event(job, "captcha", "requesting Turnstile token")
            try:
                token = await solver.solve(page_url, sitekey, action="signup")
                self.event(job, "captcha", "Turnstile token ready")
            except TurnstileSolverUnavailableError as exc:
                token = await self.request_manual_captcha(job, email, page_url, sitekey, "signup", str(exc))
                self.event(job, "captcha", "manual Turnstile token received from user")

            max_proxy_attempts = 4 if pool.status().get("enabled") else 1
            proxy = None
            clerk_sid = None
            clerk_org = None
            clerk_exp = None
            done = None
            cookie = ""
            for attempt in range(1, max_proxy_attempts + 1):
                proxy = await pool.get("register:" + email)
                try:
                    async with httpx.AsyncClient(
                        base_url="https://clerk.justsimple.chat",
                        proxy=proxy,
                        timeout=30,
                        follow_redirects=True,
                        trust_env=False,
                    ) as c:
                        self.event(job, "clerk_client", f"creating Clerk browser client (attempt {attempt}/{max_proxy_attempts})")
                        response = await c.post("/v1/client", headers=headers, params=params)
                        client_payload = self.clerk_json(response)
                        client = client_payload.get("response", client_payload)
                        client_id = client.get("id")
                        if not response.is_success or not client_id:
                            raise RuntimeError(f"Clerk client HTTP {response.status_code}: {client_payload}")
                        self.event(job, "clerk_client", f"client created: {client_id}")

                        response = await c.post(
                            "/v1/client/sign_ups",
                            headers=headers,
                            params=params,
                            data={"email_address": email, "password": password, "captcha_token": token, "captcha_widget_type": "smart"},
                        )
                        signup_payload = self.clerk_json(response)
                        signup = signup_payload.get("response", signup_payload)
                        sid = signup.get("id")
                        if not response.is_success or not sid:
                            if _is_email_taken_error(signup_payload):
                                if mailbox:
                                    await outlook_pool.mark_used(email); marked_used = True
                                self.event(job, "email", f"email already registered on Clerk: {email}", "warning")
                            raise RuntimeError(f"Clerk sign-up HTTP {response.status_code}: {signup_payload}")
                        self.event(job, "signup", f"sign-up created: {sid}")

                        attempt_existing_ids = existing_ids if mailbox else await worker_mail.snapshot(jwt)
                        response = await c.post(f"/v1/client/sign_ups/{sid}/prepare_verification", headers=headers, params=params, data={"strategy": "email_code"})
                        if not response.is_success:
                            raise RuntimeError(f"prepare verification HTTP {response.status_code}: {response.text[:800]}")
                        self.event(job, "verification", "verification email requested; polling mailbox")

                        code = await outlook_pool.wait_code(mailbox, attempt_existing_ids) if mailbox else await self.code(jwt, existing_ids=attempt_existing_ids)
                        self.event(job, "verification", "verification code received")

                        response = await c.post(
                            f"/v1/client/sign_ups/{sid}/attempt_verification",
                            headers=headers,
                            params=params,
                            data={"strategy": "email_code", "code": code},
                        )
                        done_payload = self.clerk_json(response)
                        done = done_payload.get("response", done_payload)
                        if not response.is_success or done.get("status") != "complete":
                            raise RuntimeError(f"Clerk verification HTTP {response.status_code}: {done_payload}")

                        self.event(job, "organization", "activating Clerk organization and session")
                        clerk_sid, clerk_org, _, clerk_exp = await activate_clerk_client(c, session_id=done.get("created_session_id"))
                        self.event(job, "organization", f"Clerk session activated: session={clerk_sid}, org={clerk_org}")
                        cookie = format_cookies({ck.name: ck.value for ck in c.cookies.jar if ck.name and ck.value})
                        await pool.succeed(proxy)
                        break
                except (httpx.TransportError, ValueError, TimeoutError, OSError) as exc:
                    await pool.fail("register:" + email, proxy, reason=str(exc))
                    self.event(job, "proxy", f"proxy error during registration ({exc}); retrying", "warning")
                    if attempt >= max_proxy_attempts:
                        raise
                except Exception as exc:
                    # Catch socksio/h11 ProtocolError or proxy tunnel errors without swallowing Clerk RuntimeError
                    if isinstance(exc, RuntimeError) and str(exc).startswith(("Clerk ", "prepare verification", "verification email")):
                        raise
                    await pool.fail("register:" + email, proxy, reason=str(exc))
                    self.event(job, "proxy", f"proxy error during registration ({type(exc).__name__}: {exc}); retrying", "warning")
                    if attempt >= max_proxy_attempts:
                        raise
            assert done is not None

            account = await self.accounts.add({
                "kind": "registered",
                "email_provider": email_mode,
                "email": email,
                "password": password,
                "cookie": cookie,
                "upstream_id": done.get("created_user_id"),
                "clerk_session_id": clerk_sid,
                "clerk_org_id": clerk_org,
                "clerk_session_expire_at": clerk_exp,
            })
            if mailbox:
                await outlook_pool.mark_used(email); marked_used = True
            await self.accounts.check(account)
            self.event(job, "complete", f"account saved: {email}")
            return account
        except OutlookUnusableError as exc:
            await outlook_pool.mark_used(email)
            marked_used = True
            self.event(job, "email", f"Outlook mailbox unusable; marked used: {email} ({exc})", "warning")
            raise
        except Exception as exc:
            if email_mode == "worker" and "@" in email and (not email_domain or email_domain == "random"):
                err_s = str(exc).lower()
                if "timeout" in err_s or "domain" in err_s or "disposable" in err_s or "blocked" in err_s:
                    worker_mail.mark_domain_bad(email.split("@", 1)[1], str(exc))
            raise
        finally:
            if mailbox and not marked_used:
                await outlook_pool.release(email)

    async def start(self, count, kind="registered", concurrency=None, email_mode=None, email_domain=None):
        email_mode=(email_mode or os.getenv("REGISTER_EMAIL_MODE","outlook")).strip().lower()
        default_conc = max(1, int(os.getenv("REGISTER_CONCURRENCY", "2")))
        eff_conc = max(1, min(int(concurrency if concurrency is not None else default_conc), count, 20))
        job = {
            "id": str(int(time.time() * 1000)),
            "kind": kind,
            "email_mode": email_mode if kind == "registered" else None,
            "email_domain": email_domain if kind == "registered" and email_mode == "worker" else None,
            "target": count,
            "concurrency": eff_conc,
            "completed": 0,
            "failed": 0,
            "running": True,
            "pending_captchas": [],
            "errors": [],
            "logs": [],
            "created_at": time.time(),
        }
        self.jobs[job["id"]] = job
        self.event(job, "start", f"registration task started: kind={kind}, email_mode={email_mode}, email_domain={email_domain or 'default'}, target={count}, concurrency={eff_conc}")

        async def run():
            sem = asyncio.Semaphore(eff_conc)

            async def one():
                async with sem:
                    try:
                        await (self.guest() if kind == "guest" else self.registered(job, email_mode, email_domain=email_domain))
                        job["completed"] += 1
                    except Exception as exc:
                        job["failed"] += 1
                        error = f"{type(exc).__name__}: {exc}"
                        job["errors"] = (job["errors"] + [error])[-20:]
                        self.event(job, "failed", error, "error")

            await asyncio.gather(*(one() for _ in range(count)))
            job["running"] = False
            job["finished_at"] = time.time()
            self.event(job, "finish", f"task finished: completed={job['completed']}, failed={job['failed']}")

        self.tasks[job["id"]] = asyncio.create_task(run())
        return job
