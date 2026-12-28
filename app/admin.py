from pathlib import Path
import os
import time
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from app.clerk import clerk_sessions
from app.outlook import outlook_pool
from app.proxy_pool import pool
from app.turnstile import solver
from app.upstream import UpstreamError, fetch_available_models, stream
from app.worker_mail import worker_mail

router=APIRouter()

class RegisterBody(BaseModel):
    count:int=Field(ge=1)
    kind:str="registered"
    concurrency:int|None=Field(default=None,ge=1,le=20)
    email_mode:str=Field(default_factory=lambda:os.getenv("REGISTER_EMAIL_MODE","outlook"))
    email_domain:str|None=None

class CaptchaSubmitBody(BaseModel):
    token_id:str
    token:str=""
    cancel:bool=False

class ImportBody(BaseModel):
    cookies:list[str]

class Indexes(BaseModel):
    ids:list[str]=Field(default_factory=list)

class BulkToggleBody(BaseModel):
    ids:list[str]=Field(default_factory=list)
    enabled:bool

class ChatTestBody(BaseModel):
    model:str="google/gemini-3.5-flash-lite"
    prompt:str=Field(min_length=1,max_length=4000)
    image_data_url:str|None=None

class ProxyConfigBody(BaseModel):
    enabled:bool|None=None
    mode:str|None=None
    hybrid_policy:str|None=None
    strategy:str|None=None
    protocol:str|None=None
    allow_direct:bool|None=None
    cooldown_seconds:float|None=Field(default=None,ge=5,le=86400)
    refresh_seconds:float|None=Field(default=None,ge=30,le=86400)
    source_url:str|None=None
    feedback_url:str|None=None

class ProxyListBody(BaseModel):
    text:str
    enable:bool|None=None

def state(request:Request): return request.app.state

def public_account(x:dict):
    return (
        {k:v for k,v in x.items() if k not in {"cookie","password"}}
        | {
            "cookie_hint":x.get("cookie","")[:12]+"..." if x.get("cookie") else "",
            "has_password":bool(x.get("password")),
            "has_outlook":outlook_pool.find_by_address(x.get("email")) is not None,
            "has_worker_email":worker_mail.can_recover(x.get("email")),
        }
    )

@router.get("/dashboard",response_class=HTMLResponse,include_in_schema=False)
async def dashboard():
    return HTMLResponse(
        Path(__file__).with_name("dashboard.html").read_text("utf-8"),
        headers={"Cache-Control":"no-store"},
    )

@router.get("/overview")
async def overview(s=Depends(state)):
    items=s.accounts.items
    expiries=[x["clerk_session_expire_at"] for x in items if x.get("enabled",True) and x.get("alive",False) and isinstance(x.get("clerk_session_expire_at"),(int,float))]
    return {
        "total":len(items),
        "alive":sum(x.get("alive",False) and x.get("enabled",True) and x.get("remaining") != 0 for x in items),
        "remaining":sum(x.get("remaining") or 0 for x in items if x.get("enabled",True) and x.get("alive",False)),
        "limit_total":sum(x.get("limit") or 0 for x in items if x.get("enabled",True) and x.get("alive",False)),
        "disabled":sum(not x.get("enabled",True) for x in items),
        "registered":sum(x.get("kind")=="registered" for x in items),
        "guest":sum(x.get("kind")=="guest" for x in items),
        "imported":sum(x.get("kind")=="imported" for x in items),
        "earliest_session_expire_at":min(expiries) if expiries else None,
        "default_register_concurrency":max(1,min(20,int(os.getenv("REGISTER_CONCURRENCY","2")))),
        "email_domains":worker_mail.domains(),
        "worker_configured":worker_mail.is_configured(),
        "proxy":pool.status(),
        "turnstile":solver.status(),
        "jobs":list(s.registrations.jobs.values())[-20:],
    }

@router.get("/models")
async def admin_models():
    ids=await fetch_available_models()
    return {"models":ids,"count":len(ids)}

@router.post("/chat/test")
async def admin_chat_test(body:ChatTestBody,s=Depends(state)):
    started=time.perf_counter()
    has_img=bool((body.image_data_url or "").strip())
    try:
        account=await s.accounts.select(prefer_registered=has_img)
    except RuntimeError as exc:
        raise HTTPException(503,str(exc)) from exc
    if has_img:
        content=[
            {"type":"text","text":body.prompt},
            {"type":"image_url","image_url":{"url":body.image_data_url.strip()}},
        ]
    else:
        content=body.prompt
    chunks=[]
    try:
        async for delta in stream(account,[{"role":"user","content":content}],body.model):
            chunks.append(delta)
        account["last_error"]=""
        await s.accounts.save()
    except UpstreamError as exc:
        if exc.retryable:
            account["failures"]=account.get("failures",0)+1
            account["last_error"]=str(exc)
            await s.accounts.save()
        raise HTTPException(exc.status_code or 502,str(exc)) from exc
    except Exception as exc:
        account["failures"]=account.get("failures",0)+1
        account["last_error"]=str(exc)
        await s.accounts.save()
        raise HTTPException(502,str(exc)) from exc
    return {
        "model":body.model,
        "account":account.get("email") or account.get("upstream_id") or account["id"],
        "latency_ms":round((time.perf_counter()-started)*1000),
        "reply":"".join(chunks),
    }

@router.get("/accounts")
async def accounts(s=Depends(state)):
    return [public_account(x) for x in s.accounts.items]

@router.post("/accounts/import")
async def import_accounts(body:ImportBody,s=Depends(state)):
    added=[]
    for cookie in body.cookies:
        if cookie.strip():
            added.append(await s.accounts.add({"kind":"imported","email":None,"cookie":cookie.strip()}))
    return {"added":len(added)}

def find(s,id):
    item=next((x for x in s.accounts.items if x["id"]==id),None)
    if not item: raise HTTPException(404,"account not found")
    return item

@router.post("/accounts/bulk/check")
async def bulk_check(body:Indexes,s=Depends(state)):
    targets=[find(s,id) for id in body.ids] if body.ids else list(s.accounts.items)
    await s.accounts.check_all(targets)
    return {"checked":len(targets)}

@router.post("/accounts/bulk/toggle")
async def bulk_toggle(body:BulkToggleBody,s=Depends(state)):
    targets=[find(s,id) for id in body.ids]
    for item in targets:
        item["enabled"]=body.enabled
    await s.accounts.save()
    return {"updated":len(targets),"enabled":body.enabled}

@router.post("/accounts/bulk/delete")
async def bulk_delete(body:Indexes,s=Depends(state)):
    id_set=set(body.ids)
    before=len(s.accounts.items)
    s.accounts.items=[x for x in s.accounts.items if x["id"] not in id_set]
    await s.accounts.save()
    return {"deleted":before-len(s.accounts.items)}

@router.post("/accounts/{id}/check")
async def check(id:str,s=Depends(state)):
    return public_account(await s.accounts.check(find(s,id)))

@router.post("/accounts/{id}/relogin")
async def relogin(id:str,s=Depends(state)):
    item=find(s,id)
    try:
        updated=await s.accounts.relogin(item)
    except Exception as exc:
        raise HTTPException(400,str(exc)) from exc
    return public_account(updated)

@router.patch("/accounts/{id}/toggle")
async def toggle(id:str,s=Depends(state)):
    item=find(s,id); item["enabled"]=not item.get("enabled",True); await s.accounts.save(); return public_account(item)

@router.delete("/accounts/{id}")
async def delete(id:str,s=Depends(state)):
    find(s,id); s.accounts.items=[x for x in s.accounts.items if x["id"]!=id]; await s.accounts.save(); return {"deleted":id}

@router.post("/register")
async def register(body:RegisterBody,s=Depends(state)):
    if body.kind not in {"registered","guest"}: raise HTTPException(400,"kind must be registered or guest")
    if body.email_mode not in {"outlook","worker"}: raise HTTPException(400,"email_mode must be outlook or worker")
    return await s.registrations.start(body.count,body.kind,body.concurrency,body.email_mode,email_domain=body.email_domain)

@router.post("/register/{job_id}/captcha")
async def submit_captcha(job_id:str,body:CaptchaSubmitBody,s=Depends(state)):
    try:
        return s.registrations.submit_captcha(job_id,body.token_id,body.token,body.cancel)
    except KeyError as exc:
        raise HTTPException(404,str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc

@router.get("/proxy")
async def proxy_info():
    await pool.refresh()
    return {"status":pool.status(),"nodes":pool.nodes()}

@router.put("/proxy/config")
async def proxy_update_config(body:ProxyConfigBody):
    try:
        status=await pool.update_config(
            enabled=body.enabled,
            mode=body.mode,
            hybrid_policy=body.hybrid_policy,
            strategy=body.strategy,
            protocol=body.protocol,
            allow_direct=body.allow_direct,
            cooldown_seconds=body.cooldown_seconds,
            refresh_seconds=body.refresh_seconds,
            source_url=body.source_url,
            feedback_url=body.feedback_url,
        )
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc
    return {"status":status,"nodes":pool.nodes()}

@router.post("/proxy/list")
async def proxy_save_list(body:ProxyListBody):
    if body.enable is not None:
        await pool.update_config(enabled=body.enable)
    result=await pool.save_custom_list(body.text)
    return {**result,"nodes":pool.nodes()}

@router.post("/proxy/test")
async def proxy_test(s=Depends(state)):
    cookie_header=""
    probe_acc=next((x for x in s.accounts.items if x.get("enabled",True) and x.get("alive",True) and x.get("kind")=="registered"),None)
    if probe_acc:
        try:
            proxy=await pool.get(probe_acc["id"])
            cookie_header,_=await clerk_sessions.get_cookie(probe_acc,proxy=proxy,allow_relogin=False)
        except Exception:
            cookie_header=""
    results=await pool.test_all(cookie_header=cookie_header)
    return {"results":results,"status":pool.status(),"nodes":pool.nodes()}

@router.post("/proxy/refresh")
async def proxy_refresh():
    await pool.refresh(force=True); return pool.status()
