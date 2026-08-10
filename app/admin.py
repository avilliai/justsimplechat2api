from pathlib import Path
import os
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from app.proxy_pool import pool

router=APIRouter()
class RegisterBody(BaseModel): count:int=Field(ge=1,le=100); kind:str="registered"
class ImportBody(BaseModel): cookies:list[str]
class Indexes(BaseModel): ids:list[str]

def state(request:Request): return request.app.state

@router.get("/dashboard",response_class=HTMLResponse,include_in_schema=False)
async def dashboard(): return Path(__file__).with_name("dashboard.html").read_text("utf-8")

@router.get("/overview")
async def overview(s=Depends(state)):
    items=s.accounts.items
    return {"total":len(items),"alive":sum(x.get("alive",False) and x.get("enabled",True) and x.get("remaining") != 0 for x in items),"remaining":sum(x.get("remaining") or 0 for x in items if x.get("enabled",True)),"disabled":sum(not x.get("enabled",True) for x in items),"registered":sum(x.get("kind")=="registered" for x in items),"proxy":pool.status(),"jobs":list(s.registrations.jobs.values())[-20:]}

@router.get("/accounts")
async def accounts(s=Depends(state)):
    return [{k:v for k,v in x.items() if k not in {"cookie","password"}}|{"cookie_hint":x.get("cookie","")[:10]+"..."} for x in s.accounts.items]

@router.post("/accounts/import")
async def import_accounts(body:ImportBody,s=Depends(state)):
    added=[]
    for cookie in body.cookies:
        if cookie.strip(): added.append(await s.accounts.add({"kind":"imported","email":None,"cookie":cookie.strip()}))
    return {"added":len(added)}

def find(s,id):
    item=next((x for x in s.accounts.items if x["id"]==id),None)
    if not item: raise HTTPException(404,"account not found")
    return item

@router.post("/accounts/{id}/check")
async def check(id:str,s=Depends(state)): return await s.accounts.check(find(s,id))

@router.patch("/accounts/{id}/toggle")
async def toggle(id:str,s=Depends(state)):
    item=find(s,id); item["enabled"]=not item.get("enabled",True); await s.accounts.save(); return item

@router.delete("/accounts/{id}")
async def delete(id:str,s=Depends(state)):
    find(s,id); s.accounts.items=[x for x in s.accounts.items if x["id"]!=id]; await s.accounts.save(); return {"deleted":id}

@router.post("/accounts/bulk/check")
async def bulk_check(body:Indexes,s=Depends(state)):
    results=[]
    for id in body.ids: results.append(await s.accounts.check(find(s,id)))
    return {"checked":len(results)}

@router.post("/register")
async def register(body:RegisterBody,s=Depends(state)):
    if body.kind not in {"registered","guest"}: raise HTTPException(400,"kind must be registered or guest")
    return await s.registrations.start(body.count,body.kind)

@router.post("/proxy/refresh")
async def proxy_refresh(): await pool.refresh(force=True); return pool.status()
