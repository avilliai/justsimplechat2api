import json
import pytest
from app.accounts import AccountManager
from app.chat import backoff
from app.chat import injected
from app.tools import BEGIN, END, annotate, check_truncation, parse, tool_sse, validate

def test_backoff_is_exponential_and_capped(monkeypatch):
    monkeypatch.setattr("app.chat.random.uniform", lambda a,b: 0)
    assert [backoff(x) for x in range(1,6)] == [1,2,4,8,10]

def test_tool_call_parse_and_required_validation():
    text='before @@TOOL_CALL_BEGIN@@ {"name":"weather","arguments":{"city":"Shanghai"}} @@TOOL_CALL_END@@ after'
    clean,calls=parse(text)
    tools=[{"type":"function","function":{"name":"weather","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]
    assert clean == "before  after"
    assert validate(calls[0],tools) == (True,[])
    calls[0]["arguments"]={}
    assert validate(calls[0],tools) == (False,["city"])

def test_tool_annotations_and_unknown_tool_match_reference_behavior():
    tools=[{"type":"function","function":{"name":"weather","parameters":{"type":"object","properties":{"city":{"type":"string","description":"城市"},"unit":{"type":"string"}},"required":["city"]}}}]
    marked=annotate(tools)[0]["function"]["parameters"]
    assert marked["properties"]["city"]["description"].startswith("【必填】")
    assert marked["properties"]["unit"]["description"].startswith("【可选】")
    assert validate({"name":"not_declared","arguments":{}},tools) == (True,[])

def test_truncated_call_filters_retry_tool():
    tools=[{"type":"function","function":{"name":"first"}},{"type":"function","function":{"name":"second"}}]
    truncated,fallback,next_tools=check_truncation(f"准备执行\n{BEGIN}\n{{\"name\":\"second\",\"arguments\":{{",tools)
    assert truncated is True and fallback == "准备执行"
    assert len(next_tools)==1 and next_tools[0]["function"]["name"]=="second"

def test_injection_position_and_stream_frames():
    base=[{"role":"system","content":"original"},{"role":"user","content":"hello"}]
    messages=injected(base,[{"type":"function","function":{"name":"ping","parameters":{"type":"object","properties":{},"required":[]}}}])
    assert messages[0]["content"]=="original" and BEGIN in messages[1]["content"]
    output=tool_sse([{"id":"call_1","name":"ping","arguments":{}}],"working","model")
    assert '"role": "assistant"' in output and '"tool_calls"' in output
    assert '"finish_reason": "tool_calls"' in output and output.endswith("data: [DONE]\n\n")

@pytest.mark.asyncio
async def test_exhausted_account_not_selected(tmp_path):
    manager=AccountManager(tmp_path/"accounts.json")
    await manager.add({"cookie":"a=1","remaining":0})
    available=await manager.add({"cookie":"b=2","remaining":3})
    assert await manager.select() == available
