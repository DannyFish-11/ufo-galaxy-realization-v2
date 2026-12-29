"""用过一次工具之后,下一步还能不能走下去 —— 各家对着一个**照官方规则拒收**的真服务器跑。

2026-12-26 之前,Claude、GPT-6(Responses)、DeepSeek 都断在这一步:第一轮调用工具是好的,把结果带回去那一轮
上游回 400。单看第一轮、或者只看请求体"像不像",都发现不了。所以这里的服务器替上游把关:形状不对就 400。
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from core.llm_adapters import AnthropicAdapter, OpenAIAdapter, ResponsesAdapter
from core.llm_types import ProviderConfig

TOOLS = [{"type": "function", "function": {"name": "read", "description": "", "parameters": {"type": "object"}}}]
SAMPLING = {"temperature", "top_p", "top_k", "logprobs"}


def _why_claude_refuses(b):
    if SAMPLING & set(b):
        return "sampling params"
    asked = set()
    for m in b["messages"]:
        if m["role"] not in ("user", "assistant") or not m["content"] or "tool_calls" in m:
            return f"bad message {m}"
        for block in m["content"] if isinstance(m["content"], list) else []:
            if block["type"] == "tool_use":
                asked.add(block["id"])
            elif block["type"] == "tool_result":
                asked.discard(block["tool_use_id"])
        if m["role"] == "user" and asked:
            return "tool_use without tool_result"
    return "prefill" if b["messages"][-1]["role"] == "assistant" else ""


def _why_responses_refuses(b):
    if SAMPLING & set(b):
        return "sampling params"
    calls = {i["call_id"] for i in b["input"] if i.get("type") == "function_call"}
    outs = {i["call_id"] for i in b["input"] if i.get("type") == "function_call_output"}
    if calls != outs or any(i.get("role") == "tool" or "tool_calls" in i for i in b["input"]):
        return "bad tool items"
    return ""


def _why_chat_refuses(b):
    said = [m for m in b["messages"] if m["role"] == "assistant"]
    if any(set(c) - {"id", "type", "function", "extra_content"} for m in said for c in m.get("tool_calls") or []):
        return "unknown field in tool_calls"
    if b["model"].startswith("deepseek") and any(not m.get("reasoning_content") for m in said):
        return "The reasoning_content in the thinking mode must be passed back to the API."
    if b["model"].startswith("kimi") and SAMPLING & set(b):
        return "invalid temperature"
    if b["model"].startswith("gemini") and any(
        "thought_signature" not in c["tool_calls"][0].get("extra_content", {}).get("google", {})
        for c in said
        if c.get("tool_calls")
    ):
        return "missing thought_signature"
    return ""


def _claude_events(tool):
    yield {"type": "message_start", "message": {"usage": {"input_tokens": 7}}}
    if tool:
        yield {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "t1", "name": "read", "input": {}},
        }
        for piece in ('{"p"', ": 1}"):
            yield {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": piece},
            }
    else:
        yield {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}
        yield {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}
        for piece in ("好", "了"):
            yield {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": piece}}
    yield {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}}
    yield {"type": "message_stop"}


def _responses_events(tool):
    call = {"type": "function_call", "call_id": "t1", "name": "read", "arguments": '{"p": 1}'}
    text = {"type": "message", "content": [{"type": "output_text", "text": "好了"}]}
    if not tool:
        for piece in ("好", "了"):
            yield {"type": "response.output_text.delta", "delta": piece}
    done = {"output": [call if tool else text], "usage": {"input_tokens": 7, "output_tokens": 3}}
    yield {"type": "response.completed", "response": done}


def _chat_events(tool):
    yield {"choices": [{"delta": {"reasoning_content": "先看"}}]}
    yield {"choices": [{"delta": {"reasoning_content": "文件"}}]}
    if tool:
        call = {"index": 0, "id": "t1", "type": "function", "function": {"name": "read", "arguments": '{"p": 1}'}}
        call["extra_content"] = {"google": {"thought_signature": "sig"}}
        yield {"choices": [{"delta": {"tool_calls": [call]}}]}
    else:
        for piece in ("好", "了"):
            yield {"choices": [{"delta": {"content": piece}}]}
    yield {"choices": [{"delta": {}, "finish_reason": "tool_calls" if tool else "stop"}]}
    yield {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}


RULES = {
    "/messages": (_why_claude_refuses, _claude_events),
    "/responses": (_why_responses_refuses, _responses_events),
    "/chat/completions": (_why_chat_refuses, _chat_events),
}


@pytest.fixture
def upstream():
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body)
            refuse, events = RULES[self.path]
            why = refuse(body)
            self.send_response(400 if why else 200)
            self.end_headers()
            if why:
                self.wfile.write(why.encode())
                return
            for event in events(tool=len(seen) == 1):
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", seen
    srv.shutdown()


class Sink:
    def __init__(self):
        self.pieces, self.resets = [], 0

    def feed(self, piece):
        self.pieces.append(piece)

    def ready_to_stop(self):
        return False

    def reset(self):
        self.resets += 1


def _adapter(cls, name, model, url="http://x"):
    return cls(ProviderConfig(name=name, api_key="k", base_url=url, models=[model], default_model=model))


async def _two_steps(adapter, model, history):
    """循环里就是这么做的:把 tool_calls 原样抄进历史,接上工具结果,再问一次。"""
    first = await adapter.chat(history, model, tools=TOOLS, stream=Sink())
    call = first.tool_calls[0]
    assert (call["id"], call["function"]["name"]) == ("t1", "read")
    assert json.loads(call["function"]["arguments"]) == {"p": 1}
    history += [
        {"role": "assistant", "content": first.content or None, "tool_calls": first.tool_calls},
        {"role": "tool", "tool_call_id": "t1", "content": "甲"},
    ]
    sink = Sink()
    return await adapter.chat(history, model, tools=TOOLS, stream=sink), sink


VENDORS = [
    (AnthropicAdapter, "anthropic", "claude-opus-5-6"),
    (ResponsesAdapter, "openai", "gpt-6.2-sol"),
    (OpenAIAdapter, "deepseek", "deepseek-flash"),
    (OpenAIAdapter, "moonshot", "kimi-k3.1-pro"),
    (OpenAIAdapter, "google", "gemini-4-hydrogen"),
]


@pytest.mark.parametrize("cls,name,model", VENDORS, ids=lambda v: v if isinstance(v, str) else "")
def test_the_step_after_a_tool_call_goes_through_and_streams(upstream, cls, name, model):
    url, seen = upstream
    answer, sink = asyncio.run(_two_steps(_adapter(cls, name, model, url), model, [{"role": "user", "content": "看"}]))
    assert answer.content == "好了" and sink.pieces == ["好", "了"], "没有逐字出来"
    assert (answer.input_tokens, answer.output_tokens) == (7, 3)
    assert sink.resets == 0 and len(seen) == 2, "流式没走通,退回了非流式重发"


def test_the_reasoning_that_goes_back_is_the_real_one(upstream):
    url, seen = upstream
    adapter = _adapter(OpenAIAdapter, "deepseek", "deepseek-flash", url)
    asyncio.run(_two_steps(adapter, "deepseek-flash", [{"role": "user", "content": "看"}]))
    said = [m for m in seen[1]["messages"] if m["role"] == "assistant"]
    assert [m["reasoning_content"] for m in said] == ["先看文件"]


@pytest.mark.parametrize("cls,name,model", VENDORS, ids=lambda v: v if isinstance(v, str) else "")
def test_a_task_can_change_vendor_half_way(upstream, cls, name, model):
    """上一家挂了换一家接着办:别家的思考、别家的附加字段都不能带过去,id 的写法也要归一。"""
    url, _ = upstream
    call = {"id": "functions.read:0", "type": "function", "function": {"name": "read", "arguments": "{}"}}
    call.update(_from="elsewhere", reasoning_content="别家想的", extra_content={"google": {}})
    history = [
        {"role": "user", "content": "看"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "functions.read:0", "content": "甲"},
        {"role": "assistant", "content": "看过了"},
        {"role": "tool", "tool_call_id": "早就修剪掉的", "content": "孤儿"},
        {"role": "user", "content": "继续"},
    ]
    answer = asyncio.run(_adapter(cls, name, model, url).chat(history, model, tools=TOOLS, stream=Sink()))
    assert answer.tool_calls, "上游没收下"


def test_thinking_models_get_room_and_time_to_finish():
    adapter = _adapter(AnthropicAdapter, "anthropic", "claude-sonnet-5-6")
    body = {"max_tokens": 5}
    adapter._fit_to_model(body, "claude-sonnet-5-6", "max_tokens")
    assert body["max_tokens"] >= 16000, "上限给小了,想完就没有额度作答"

    async def timeout():
        return (await adapter._get_client()).timeout

    limit = asyncio.run(timeout())
    assert limit.read >= 300 and limit.connect <= 60


def test_gpt_on_chat_completions_uses_the_new_limit_field(monkeypatch):
    adapter, sent = _adapter(OpenAIAdapter, "openai", "gpt-5.6"), {}

    async def post(url, *, headers, body):
        sent.update(body)
        raise httpx.ConnectError("够了")

    monkeypatch.setattr(adapter, "_post_with_retry", post)
    with pytest.raises(httpx.ConnectError):
        asyncio.run(adapter.chat([{"role": "user", "content": "x"}], "gpt-5.6"))
    assert "max_tokens" not in sent and sent["max_completion_tokens"] >= 16000


def test_a_refusal_is_said_out_loud():
    """Claude 拒答是 HTTP 200、正文多半是空的。不说出来,用户看到的是一段空白。"""
    adapter = _adapter(AnthropicAdapter, "anthropic", "claude-opus-5-6")
    data = {"content": [], "stop_reason": "refusal", "stop_details": {"category": "cyber"}}
    assert "cyber" in adapter._to_response(data, "claude-opus-5-6", 0.0).content
