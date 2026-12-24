"""带工具的一轮,工具真的送到模型手里 —— 不管走哪条选路、对面是官方地址还是中转站。

此前 ``chat()`` 判传输时传的是调用方强制指定的 ``model``(平时是 None)而不是实际选中的型号,
「工具只在 /responses 上工作」永远判不中;智能体办事的每一轮都带着 0 个工具去问模型,得到一句「好的」。
这里不替换适配器,只在 HTTP 那一层看**真正发出去的请求**。
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from core.multi_llm_router import MultiLLMRouter

TOOLS = [
    {"type": "function", "function": {"name": "devices__invoke", "description": "d", "parameters": {"type": "object"}}}
]
ASK = [{"role": "user", "content": "帮我把客厅灯关了"}]


class _Upstream:
    def __init__(self, has_responses: bool):
        self.has_responses, self.sent = has_responses, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        path = request.url.path.rsplit("/v1", 1)[-1]
        self.sent.append((path, body.get("model"), len(body.get("tools") or [])))
        if path == "/responses":
            if not self.has_responses:
                return httpx.Response(404, json={"error": {"message": "Invalid URL (POST /v1/responses)"}})
            out = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "好"}]}]
            return httpx.Response(200, json={"id": "r", "status": "completed", "output": out, "usage": {}})
        choice = {"index": 0, "message": {"role": "assistant", "content": "好"}, "finish_reason": "stop"}
        return httpx.Response(200, json={"id": "x", "model": body.get("model"), "choices": [choice], "usage": {}})


@pytest.fixture
def router(monkeypatch):
    for key in (
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "OLLAMA_MODEL",
        "GALAXY_RESPONSES_PROVIDERS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    made = MultiLLMRouter()
    for name in [n for n in made.providers if n != "openai"]:
        made.providers.pop(name)
        made.adapters.pop(name, None)
    # 选型号的打分不是这里要核的:固定选中「工具只在 /responses 上工作」的那个
    routed = made.route

    def _route(*a, **kw):
        decision = routed(*a, **kw)
        decision.model = "gpt-6-astra"
        return decision

    monkeypatch.setattr(made, "route", _route)
    return made


def _upstream(monkeypatch, has_responses):
    up = _Upstream(has_responses)
    real = httpx.AsyncClient.__init__

    def _init(self, *a, **kw):
        kw["transport"] = httpx.MockTransport(up)
        real(self, *a, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _init)
    return up


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["chat", "chat_cascade"])
async def test_tools_arrive_over_responses_when_the_model_needs_it(monkeypatch, router, call):
    up = _upstream(monkeypatch, has_responses=True)
    monkeypatch.setattr(router, "_cost_ordered_ladder", lambda *_a, **_k: [("openai", "gpt-6-astra")])
    from core.llm_types import TaskType

    await getattr(router, call)(ASK, task_type=TaskType.REASONING, tools=TOOLS)
    assert up.sent and up.sent[-1] == ("/responses", "gpt-6-astra", 1), up.sent


@pytest.mark.asyncio
async def test_a_relay_without_responses_still_gets_the_tools(monkeypatch, router):
    up = _upstream(monkeypatch, has_responses=False)
    from core.llm_types import TaskType

    reply = await router.chat(ASK, task_type=TaskType.REASONING, tools=TOOLS)
    assert reply.content == "好" and reply.provider == "openai"
    assert up.sent[0][0] == "/responses"
    path, model, tools = up.sent[-1]
    assert (path, tools) == ("/chat/completions", 1) and model != "gpt-6-astra", up.sent
    assert router.providers["openai"].error_count == 0, "没有这个接口不算这家坏了"

    up.sent.clear()
    await router.chat(ASK, task_type=TaskType.REASONING, tools=TOOLS)
    assert [p for p, _, _ in up.sent] == ["/chat/completions"], "认过一次就不再去撞 404"


@pytest.mark.asyncio
async def test_several_asking_at_once_all_get_past_the_missing_responses(monkeypatch, router):
    """组队时几个人同时问:此前只有第一个撞上 404 的会换路,其余的当场「所有 AI 服务暂时不可用」。"""
    _upstream(monkeypatch, has_responses=False)
    from core.llm_types import TaskType

    said = await asyncio.gather(*[router.chat(ASK, task_type=TaskType.REASONING, tools=TOOLS) for _ in range(4)])
    assert [r.content for r in said] == ["好"] * 4
    assert router.providers["openai"].error_count == 0

    # 这家一个「工具照常能用」的型号都没有时,换不了路也要停得下来
    router._no_responses = frozenset()
    monkeypatch.setattr(router, "_model_whose_tools_work", lambda _p, model, _t: model)
    stuck = await asyncio.wait_for(router.chat(ASK, task_type=TaskType.REASONING, tools=TOOLS), 10)
    assert stuck.provider == "none"


def test_a_task_never_carries_more_tools_than_openai_takes():
    from core.context_trim import TASK_TOOLS_MAX, slim_tools
    from core.openclawd import OpenClawd

    many = OpenClawd()._collect_tools() + [
        {"type": "function", "function": {"name": f"node__{i}__run", "description": "节点动作"}} for i in range(150)
    ]
    kept = {t["function"]["name"] for t in slim_tools(many, "帮我把客厅灯关了", max_tools=TASK_TOOLS_MAX)}
    assert len(kept) == TASK_TOOLS_MAX < 128
    assert {"devices__list", "devices__invoke", "nodes__list", "nodes__invoke"} <= kept
