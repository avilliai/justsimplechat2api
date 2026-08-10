import json, uuid
import httpx
from app.proxy_pool import pool

def content_text(content):
    if isinstance(content,str): return content
    if isinstance(content,list): return "\n".join(x.get("text","") for x in content if isinstance(x,dict) and x.get("type")=="text")
    return ""

def to_ui_message(messages):
    parts=[]
    for m in messages:
        text=content_text(m.get("content"))
        if text: parts.append(f"[{m.get('role','user')}]\n{text}")
    return {"id":str(uuid.uuid4()),"role":"user","parts":[{"type":"text","text":"\n\n".join(parts)}]}

async def stream(account, messages, model):
    proxy=await pool.get(account["id"]); chat_id=str(uuid.uuid4())
    payload={"id":chat_id,"message":to_ui_message(messages),"selectedChatModel":model,"modelParameters":{},"autoRouterEnabled":False,"connectorsEnabled":True,"clientTimezone":"Asia/Shanghai"}
    headers={"accept":"text/event-stream","content-type":"application/json","origin":"https://justsimple.chat","referer":"https://justsimple.chat/chat","cookie":account["cookie"],"user-agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136 Safari/537.36"}
    try:
        async with httpx.AsyncClient(proxy=proxy,timeout=httpx.Timeout(600,connect=20),trust_env=False) as c:
            async with c.stream("POST","https://justsimple.chat/api/chat",headers=headers,json=payload) as r:
                if r.status_code != 200: raise RuntimeError(f"upstream HTTP {r.status_code}: {(await r.aread()).decode(errors='replace')[:500]}")
                got=False
                async for line in r.aiter_lines():
                    if not line.startswith("data:"): continue
                    raw=line[5:].strip()
                    if not raw or raw=="[DONE]": continue
                    try: event=json.loads(raw)
                    except ValueError: continue
                    if event.get("type") == "text-delta" and isinstance(event.get("delta"),str): got=True; yield event["delta"]
                    elif event.get("type") == "error": raise RuntimeError(event.get("errorText") or "upstream stream error")
                if not got: raise RuntimeError("upstream returned no text")
                if isinstance(account.get("remaining"), int) and account["remaining"] > 0:
                    account["remaining"] -= 1
    except Exception:
        await pool.fail(account["id"],proxy); raise
