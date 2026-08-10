import asyncio, json, os, random, time, uuid
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from app.models import ChatRequest
from app.tools import check_truncation, parse, prompt, tool_response, tool_sse, validate
from app.upstream import stream

router=APIRouter(); MAX=int(os.getenv("CHAT_MAX_RETRIES","3")); BASE=float(os.getenv("CHAT_RETRY_DELAY","1")); CAP=float(os.getenv("CHAT_RETRY_DELAY_MAX","10"))
def backoff(attempt):
    delay=min(BASE*2**(attempt-1),CAP); return delay+random.uniform(0,delay*.1)
async def collect(gen): return "".join([x async for x in gen])
def plain(text,model):
    return {"id":"chatcmpl-"+uuid.uuid4().hex[:24],"object":"chat.completion","created":int(time.time()),"model":model,"choices":[{"index":0,"message":{"role":"assistant","content":text},"finish_reason":"stop"}],"usage":None}
def sse(obj): return "data: "+json.dumps(obj,ensure_ascii=False)+"\n\n"
def injected(base,current_tools):
    messages=list(base); position=next((i+1 for i,m in enumerate(messages) if m["role"]=="system"),0); messages.insert(position,{"role":"system","content":prompt(current_tools)}); return messages
async def manager(request): return request.app.state.accounts

@router.post("/chat/completions")
async def chat(req:ChatRequest,accounts=Depends(manager)):
    base=[x.model_dump() for x in req.messages]; has_tools=bool(req.tools); original_tools=req.tools or []
    if not req.stream:
        last=RuntimeError("unknown error"); current_tools=original_tools
        for attempt in range(1,MAX+1):
            account=await accounts.select(); messages=injected(base,current_tools) if has_tools and current_tools else list(base)
            try:
                text=await collect(stream(account,messages,req.model))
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
            except Exception as exc:
                last=exc; account["failures"]=account.get("failures",0)+1; account["last_error"]=str(exc); await accounts.save()
                if attempt<MAX: await asyncio.sleep(backoff(attempt))
        raise last

    async def output():
        if has_tools:
            last=RuntimeError("unknown error"); current_tools=original_tools
            for attempt in range(1,MAX+1):
                account=await accounts.select(); messages=injected(base,current_tools)
                try:
                    text=await collect(stream(account,messages,req.model)); truncated,fallback,next_tools=check_truncation(text,original_tools)
                    if truncated:
                        if attempt<MAX: current_tools=next_tools; raise RuntimeError("Tool call unexpectedly truncated")
                        text=fallback; yield plain_sse(text,req.model); return
                    clean,calls=parse(text); invalid=[]
                    for call in calls:
                        valid,missing=validate(call,original_tools)
                        if not valid: invalid.append((call["name"],missing))
                    if invalid:
                        if attempt<MAX: raise RuntimeError(f"Tool call missing required arguments: {invalid}")
                        yield plain_sse(clean or text,req.model); return
                    yield tool_sse(calls,clean,req.model) if calls else plain_sse(clean or text,req.model); return
                except Exception as exc:
                    last=exc; account["failures"]=account.get("failures",0)+1; account["last_error"]=str(exc); await accounts.save()
                    if attempt<MAX: await asyncio.sleep(backoff(attempt))
            raise last
        cid="chatcmpl-"+uuid.uuid4().hex[:24]; now=int(time.time()); yield sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":req.model,"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":None}]})
        last=RuntimeError("unknown error")
        for attempt in range(1,MAX+1):
            account=await accounts.select()
            try:
                async for text in stream(account,base,req.model): yield sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":req.model,"choices":[{"index":0,"delta":{"content":text},"finish_reason":None}]})
                yield sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":req.model,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}); yield "data: [DONE]\n\n"; return
            except Exception as exc:
                last=exc
                if attempt<MAX: await asyncio.sleep(backoff(attempt))
        raise last
    return StreamingResponse(output(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

def plain_sse(text,model):
    cid="chatcmpl-"+uuid.uuid4().hex[:24]; now=int(time.time())
    return sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":None}]})+sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{"content":text},"finish_reason":None}]})+sse({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]})+"data: [DONE]\n\n"
