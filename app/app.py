from contextlib import asynccontextmanager
import asyncio, logging, os
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
import app.config  # noqa: F401 - ensure .env is loaded first
from app.accounts import AccountManager
from app.http_pool import close_shared_transport
from app.media import uploader
from app.register import RegistrationManager
from app.proxy_pool import pool
from app.turnstile import solver
from app.upstream import fetch_available_models
from app import chat, admin


def _extract_token(request: Request) -> str:
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if auth:
        return auth
    return request.headers.get("x-api-key", "").strip()


@asynccontextmanager
async def lifespan(app):
    accounts=AccountManager(); await accounts.load(); app.state.accounts=accounts; app.state.registrations=RegistrationManager(accounts)
    if pool.config.enabled: await pool.refresh()
    if solver.pypasser_enabled and not os.getenv("PYTEST_CURRENT_TEST"): await solver.start_pypasser()
    keep=asyncio.create_task(accounts.keep_alive())
    proxy_keep=asyncio.create_task(pool.keep_alive())
    solver_keep=asyncio.create_task(solver.keep_alive()) if solver.enabled else None
    yield
    keep.cancel()
    proxy_keep.cancel()
    if solver_keep: solver_keep.cancel()
    tasks=[t for t in (keep,proxy_keep,solver_keep) if t is not None]
    await asyncio.gather(*tasks,return_exceptions=True)
    await solver.stop_pypasser()
    await close_shared_transport()

def create_app():
    logging.basicConfig(level=getattr(logging,os.getenv("LOG_LEVEL","INFO").upper(),logging.INFO),format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app=FastAPI(title="JustSimpleChat2API",version="1.0.0",lifespan=lifespan)
    app.add_middleware(CORSMiddleware,allow_origins=["*"],allow_methods=["*"],allow_headers=["*"])
    @app.middleware("http")
    async def auth(request:Request,call_next):
        if request.method=="OPTIONS":
            return await call_next(request)
        key=os.getenv("API_KEY","").strip(); admin_key=os.getenv("ADMIN_KEY","").strip() or key
        required=admin_key if request.url.path.startswith("/admin") and request.url.path!="/admin/dashboard" else key if request.url.path.startswith("/v1") else ""
        if required and _extract_token(request)!=required:
            return JSONResponse({"detail":"invalid API key","error":{"message":"invalid API key","type":"authentication_error"}},status_code=401)
        return await call_next(request)
    app.include_router(chat.router,prefix="/v1"); app.include_router(admin.router,prefix="/admin")
    @app.get("/v1/models")
    async def models():
        ids=await fetch_available_models()
        return {"object":"list","data":[{"id":x,"object":"model","owned_by":"justsimple.chat"} for x in ids]}
    @app.get("/media/{key}",include_in_schema=False)
    async def serve_media(key:str):
        entry=uploader.store.get(key)
        if not entry:
            raise HTTPException(404,"media not found or expired")
        data,media_type=entry
        return Response(content=data,media_type=media_type,headers={"Cache-Control":"private, max-age=300","X-Content-Type-Options":"nosniff"})
    @app.get("/health")
    async def health():
        solver_status=solver.status()
        return {"status":"ok","proxy_enabled":pool.config.enabled,"turnstile_solver":solver_status}
    return app
