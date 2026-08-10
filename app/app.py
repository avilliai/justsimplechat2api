from contextlib import asynccontextmanager
import asyncio, logging, os
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from app.accounts import AccountManager
from app.register import RegistrationManager
from app.proxy_pool import pool
from app import chat, admin

@asynccontextmanager
async def lifespan(app):
    accounts=AccountManager(); await accounts.load(); app.state.accounts=accounts; app.state.registrations=RegistrationManager(accounts)
    if pool.config.enabled: await pool.refresh()
    keep=asyncio.create_task(accounts.keep_alive())
    yield
    keep.cancel()
    try: await keep
    except asyncio.CancelledError: pass

def create_app():
    logging.basicConfig(level=getattr(logging,os.getenv("LOG_LEVEL","INFO").upper(),logging.INFO),format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app=FastAPI(title="JustSimpleChat2API",version="1.0.0",lifespan=lifespan)
    app.add_middleware(CORSMiddleware,allow_origins=["*"],allow_methods=["*"],allow_headers=["*"])
    @app.middleware("http")
    async def auth(request:Request,call_next):
        key=os.getenv("API_KEY",""); admin_key=os.getenv("ADMIN_KEY",key)
        required=admin_key if request.url.path.startswith("/admin") and request.url.path!="/admin/dashboard" else key if request.url.path.startswith("/v1") else ""
        if required and request.headers.get("authorization","").removeprefix("Bearer ")!=required:
            return JSONResponse({"detail":"invalid API key"},status_code=401)
        return await call_next(request)
    app.include_router(chat.router,prefix="/v1"); app.include_router(admin.router,prefix="/admin")
    @app.get("/v1/models")
    async def models():
        ids=["google/gemini-3.5-flash-lite","openrouter/meta-llama/llama-3.1-8b-instruct"]
        return {"object":"list","data":[{"id":x,"object":"model","owned_by":"justsimple.chat"} for x in ids]}
    @app.get("/health")
    async def health(): return {"status":"ok","proxy_enabled":pool.config.enabled}
    return app
