import asyncio, json, logging, os, random, time, uuid
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from app.media import has_media
from app.models import ChatRequest
from app.tools import check_truncation, parse, prompt, tool_response, tool_sse, validate
from app.upstream import UpstreamError, stream

logger=logging.getLogger(__name__)
router=APIRouter(); MAX=int(os.getenv("CHAT_MAX_RETRIES","3")); BASE=float(os.getenv("CHAT_RETRY_DELAY","1")); CAP=float(os.getenv("CHAT_RETRY_DELAY_MAX","10"))

def backoff(attempt):
    delay=min(BASE*2**(attempt-1),CAP); return delay+random.uniform(0,delay*.1)

async def collect(gen): return "".join([x async for x in gen])

def plain(text,model):
    return {"id":"chatcmpl-"+uuid.uuid4().hex[:24],"object":"chat.completion","created":int(time.time()),"model":model,"choices":[{"index":0,"message":{"role":"assistant","content":text},"finish_reason":"stop"}],"usage":None}

def sse(obj): return "data: "+json.dumps(obj,ensure_ascii=False)+"\n\n"

def openai_error(status_code: int, message: str, error_type: str = "api_error", code: str | None = None):
    return JSONResponse({"error":{"message":message,"type":error_type,"code":code}},status_code=status_code)

def injected(base,current_tools):
    messages=list(base); position=next((i+1 for i,m in enumerate(messages) if m["role"]=="system"),0); messages.insert(position,{"role":"system","content":prompt(current_tools)}); return messages

async def manager(request: Request): return request.app.state.accounts

@router.post("/chat/completions")
async def chat(req:ChatRequest,accounts=Depends(manager)):
    base=[x.model_dump() for x in req.messages]; has_tools=bool(req.tools); original_tools=req.tools or []; needs_media=has_media(base)
    if not req.stream:
        last=RuntimeError("unknown error"); current_tools=original_tools
        for attempt in range(1,MAX+1):
            try: account=await accounts.select(prefer_registered=needs_media)
            except RuntimeError as exc: return openai_error(503,str(exc),"service_unavailable","no_available_account")
            messages=injected(base,current_tools) if has_tools and current_tools else list(base)
            try:
                text=await collect(stream(account,messages,req.model))
                account["last_error"]=""; await accounts.save()
                if not has_tools: return JSONResponse(plain(text,req.model))
                truncated,fallback,next_tools=check_truncation(text,original_tools)
                if truncated:
                    if attempt<MAX: current_tools=next_tools; raise RuntimeError("Tool call unexpectedly truncated")
                    return JSONResponse(plain(fallback,req.model))
                clean,calls=parse(text); invalid=[]
                for call in calls:
                    valid,missing=validate(call,original_tools)
                    if not valid: invalid.append((call["name"],missing))
                if invalid:
                    if attempt<MAX: raise RuntimeError(f"Tool call missing required arguments: {invalid}")
                    return JSONResponse(plain(clean or text,req.model))
                return JSONResponse(tool_response(calls,clean,req.model) if calls else plain(clean or text,req.model))
            except UpstreamError as exc:
                if not exc.retryable:
                    return openai_error(exc.status_code or 403,str(exc),"invalid_request_error")
                last=exc; account["failures"]=account.get("failures",0)+1; account["last_error"]=str(exc); await accounts.save()
                if attempt<MAX: await asyncio.sleep(backoff(attempt))
            except Exception as exc:
                last=exc; account["failures"]=account.get("failures",0)+1; account["last_error"]=str(exc); await accounts.save()
                if attempt<MAX: await asyncio.sleep(backoff(attempt))
        return openai_error(502,str(last),"upstream_error")

    if has_tools:
        last=RuntimeError("unknown error"); current_tools=original_tools; payload=None
        for attempt in range(1,MAX+1):
            try: account=await accounts.select(prefer_registered=needs_media)
            except RuntimeError as exc: return openai_error(503,str(exc),"service_unavailable","no_available_account")
            messages=injected(base,current_tools)
            try:
                text=await collect(stream(account,messages,req.model))
                account["last_error"]=""; await accounts.save()
                truncated,fallback,next_tools=check_truncation(text,original_tools)
                if truncated:
                    if attempt<MAX: current_tools=next_tools; raise RuntimeError("Tool call unexpectedly truncated")
                    payload=plain_sse(fallback,req.model); break
                clean,calls=parse(text); invalid=[]
                for call in calls:
                    valid,missing=validate(call,original_tools)
                    if not valid: invalid.append((call["name"],missing))
                if invalid:
                    if attempt<MAX: raise RuntimeError(f"Tool call missing required arguments: {invalid}")
                    payload=plain_sse(clean or text,req.model); break
                payload=tool_sse(calls,clean,req.model) if calls else plain_sse(clean or text,req.model); break
            except UpstreamError as exc:
                if not exc.retryable:
                    return openai_error(exc.status_code or 403,str(exc),"invalid_request_error")
                last=exc; account["failures"]=account.get("failures",0)+1; account["last_error"]=str(exc); await accounts.save()
                if attempt<MAX: await asyncio.sleep(backoff(attempt))
            except Exception as exc:
                last=exc; account["failures"]=account.get("failures",0)+1; account["last_error"]=str(exc); await accounts.save()
                if attempt<MAX: await asyncio.sleep(backoff(attempt))
        if payload is None:
            return openai_error(502,str(last),"upstream_error")
        async def emit_tools():
            yield payload
        return StreamingResponse(emit_tools(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

    # Streaming without tools: start upstream & get first chunk before committing HTTP 200 SSE
    last=RuntimeError("unknown error"); selected_account=None; active_gen=None; first_chunk=None
    for attempt in range(1,MAX+1):
        try: account=await accounts.select(prefer_registered=needs_media)
        except RuntimeError as exc: return openai_error(503,str(exc),"service_unavailable","no_available_account")
        gen=stream(account,base,req.model)
        try:
            first_chunk=await gen.__anext__()
            selected_account=account; active_gen=gen; break
        except StopAsyncIteration:
            await gen.aclose()
            last=RuntimeError("upstream returned no text")
            account["failures"]=account.get("failures",0)+1; account["last_error"]=str(last); await accounts.save()
            if attempt<MAX: await asyncio.sleep(backoff(attempt))
        except UpstreamError as exc:
            await gen.aclose()
            if not exc.retryable:
                return openai_error(exc.status_code or 403,str(exc),"invalid_request_error")
            last=exc; account["failures"]=account.get("failures",0)+1; account["last_error"]=str(exc); await accounts.save()
            if attempt<MAX: await asyncio.sleep(backoff(attempt))
        except Exception as exc:
            await gen.aclose()
            last=exc; account["failures"]=account.get("failures",0)+1; account["last_error"]=str(exc); await accounts.save()
            if attempt<MAX: await asyncio.sleep(backoff(attempt))

    if active_gen is None or first_chunk is None or selected_account is None:
        return openai_error(502,str(last),"upstream_error")

    async def output():
        cid="chatcmpl-"+uuid.uuid4().hex[:24]; now=int(time.time())
        try:
            yield sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":req.model,"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":None}]})
            yield sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":req.model,"choices":[{"index":0,"delta":{"content":first_chunk},"finish_reason":None}]})
            async for text in active_gen:
                yield sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":req.model,"choices":[{"index":0,"delta":{"content":text},"finish_reason":None}]})
            selected_account["last_error"]=""; await accounts.save()
        except Exception as exc:
            logger.warning("upstream stream interrupted mid-response: %s", exc)
            selected_account["failures"]=selected_account.get("failures",0)+1; selected_account["last_error"]=str(exc); await accounts.save()
        finally:
            await active_gen.aclose()
        yield sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":req.model,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]})
        yield "data: [DONE]\n\n"

    return StreamingResponse(output(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

def plain_sse(text,model):
    cid="chatcmpl-"+uuid.uuid4().hex[:24]; now=int(time.time())
    return sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":None}]})+sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{"content":text},"finish_reason":None}]})+sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]})+"data: [DONE]\n\n"
