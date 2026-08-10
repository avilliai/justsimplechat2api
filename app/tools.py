import copy, json, logging, re, time, uuid

logger=logging.getLogger(__name__); BEGIN="@@TOOL_CALL_BEGIN@@"; END="@@TOOL_CALL_END@@"
PATTERN=re.compile(rf"{re.escape(BEGIN)}\s*(.*?)\s*{re.escape(END)}",re.DOTALL)

def annotate(tools):
    annotated=copy.deepcopy(tools)
    for tool in annotated:
        func=tool if "parameters" in tool else tool.get("function",{}); params=func.get("parameters",{}); required=set(params.get("required",[]))
        for name,definition in params.get("properties",{}).items(): definition["description"]=f"{'【必填】' if name in required else '【可选】'} {definition.get('description','')}".strip()
        if required: params["_required_params_notice"]=f"以下参数为必填，绝对不能省略或传空值：{sorted(required)}"
    return annotated

def validate(call,tools):
    for tool in tools:
        func=tool if "parameters" in tool else tool.get("function",{})
        if func.get("name")!=call.get("name",""): continue
        missing=[x for x in func.get("parameters",{}).get("required",[]) if x not in call.get("arguments",{}) or call["arguments"][x] in (None,"",{},[])]
        return (False,missing) if missing else (True,[])
    return True,[]

def prompt(tools):
    tool_json=json.dumps(annotate(tools),ensure_ascii=False,indent=2)
    return f"""## 核心设定：外部工具调用系统（绝密执行协议）

你被赋予了调用外部真实系统（工具）的能力。虽然你在扮演特定的角色（如可爱的猫娘），但**当用户的要求需要真实执行（如画图、查询、搜索）时，你绝对不能只用语言"假装"执行，必须精确输出工具调用代码块！**

---

### 🚨 绝对禁止的错误模式（你必须引以为戒）

❌ **错误示范一：只演戏，不调用**
"喵呜～这就给主人画图！*咻咻咻真正的text2img启动*！画好啦，你喜欢吗？"
（**严重错误**：光用嘴说，完全没有输出 `{BEGIN}` 代码块，系统根本无法为你画图！）

❌ **错误示范二：假装已经拿到结果**
"我已经为你查到了，今天的番剧有..."
（**严重错误**：没有真正调用工具，直接靠内部过时知识瞎编！）

❌ **错误示范三：需要参数却传空对象（最常见的致命错误！）**
{BEGIN}
{{
  "name": "call_text2img",
  "arguments": {{}}
}}
{END}
（**严重错误**：`call_text2img` 的 `prompt` 是【必填】参数，传空对象 `{{}}` 等于根本没有调用！系统无法执行！）

---

### 🔒 调用前必须完成的内心自检（每次调用前默念）

在输出任何 `{BEGIN}` 块之前，你必须逐项确认：
1. 我要调用的工具名称是什么？（必须来自下方【可用工具】列表）
2. 该工具标注了【必填】的参数有哪些？（逐项列出）
3. 我是否已经为**每一个**【必填】参数填写了**具体的、非空的值**？
   - 如果某个【必填】参数我还不知道值 → **先向用户提问，不要调用！**
   - 只有所有【必填】参数都有确定值时，才允许输出代码块！
4. 我有没有给不需要参数的函数传递不需要的参数？
---

### ✅ 正确的调用格式与范例

当你判断需要调用工具时，可以先用一两句符合人设的过渡语，然后**紧接着**输出严格的 JSON 代码块，输出完 `{END}` 后**立刻停止，不再输出任何文字**。

**【完美的画图调用范例】**
管理员大人想看人家自己呀？好害羞呢，这就给你画一张最可爱的Erina喵～✨
{BEGIN}
{{
  "name": "call_text2img",
  "arguments": {{
    "prompt": "1girl, solo, light purple-light blue mixed eyes, bangs, blush, grey hair, gradient hair, blue hair, (Rella:1.2)"
  }}
}}
{END}

**注意格式细节：**
1. `{BEGIN}` 和 `{END}` 必须**独占一行**。
2. `{BEGIN}` 和 `{END}` 之间必须是**纯净的 JSON**，绝对不能有 ` ```json ` 等多余的 Markdown 标记！
3. 输出完 `{END}` 后，**不要再说任何话**（等系统返回结果后再回复）。
4. `arguments` 中**每个【必填】参数都必须有真实值**，绝不能是空字符串 `""`、`null` 或空对象 `{{}}`。

---

### 📌 工具参数规则（必须严格遵守）

- 每个参数的 `description` 字段开头已用【必填】或【可选】标注。
- 标注为【必填】的参数：**无论如何都必须提供真实值，禁止省略，禁止传空**。
- 标注为【可选】的参数：有值时填写，无值时可以省略（不要传 null 或空字符串）。
- 如果工具的 `parameters` 是 `"properties": {{}}` 且 `"required": []`，才允许传空对象 `{{}}`；否则必须严格按照 properties 定义填写。

---

### 🛠️ 当前【可用工具】列表

{tool_json}

---
**系统最终警告**：
- 再用"我已经画好了"、"魔法启动中"来糊弄用户而不输出代码块 → **严重惩罚**
- 输出代码块但【必填】参数为空或缺失 → **视同未调用，严重惩罚**
- 一旦需要使用工具，请立刻按照上述【完美范例】输出完整的 `{BEGIN}` 块！"""

def check_truncation(text,original_tools):
    begin=text.find(BEGIN); end=text.find(END)
    if begin!=-1 and end==-1:
        fallback=text[:begin].strip(); match=re.search(r'"name"\s*:\s*"([^"]+)"',text[begin:]); next_tools=original_tools
        if match:
            target=match.group(1); filtered=[t for t in original_tools if t.get("name")==target or t.get("function",{}).get("name")==target]
            if filtered: next_tools=filtered
        return True,fallback,next_tools
    return False,"",original_tools

def parse(text):
    calls=[]
    for match in PATTERN.finditer(text):
        try:
            obj=json.loads(match.group(1).strip()); calls.append({"id":"call_"+uuid.uuid4().hex[:12],"name":obj.get("name",""),"arguments":obj.get("arguments",{})})
        except json.JSONDecodeError: logger.warning("无法解析工具调用块: %r",match.group(1).strip())
    return PATTERN.sub("",text).strip(),calls

def tool_response(calls,clean,model):
    return {"id":"chatcmpl-"+uuid.uuid4().hex[:24],"object":"chat.completion","created":int(time.time()),"model":model,"choices":[{"index":0,"message":{"role":"assistant","content":clean or None,"tool_calls":[{"id":x["id"],"type":"function","function":{"name":x["name"],"arguments":json.dumps(x["arguments"],ensure_ascii=False)}} for x in calls]},"finish_reason":"tool_calls"}],"usage":None}

def tool_sse(calls,clean,model):
    now=int(time.time()); cid="chatcmpl-"+uuid.uuid4().hex[:24]; chunks=[]
    def emit(obj): return "data: "+json.dumps(obj,ensure_ascii=False)+"\n\n"
    chunks.append(emit({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":None}]}))
    if clean: chunks.append(emit({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{"content":clean},"finish_reason":None}]}))
    delta=[{"index":i,"id":x["id"],"type":"function","function":{"name":x["name"],"arguments":json.dumps(x["arguments"],ensure_ascii=False)}} for i,x in enumerate(calls)]
    chunks.append(emit({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{"tool_calls":delta},"finish_reason":None}]})); chunks.append(emit({"id":cid,"object":"chat.completion.chunk","created":now,"model":model,"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]})); chunks.append("data: [DONE]\n\n")
    return "".join(chunks)
