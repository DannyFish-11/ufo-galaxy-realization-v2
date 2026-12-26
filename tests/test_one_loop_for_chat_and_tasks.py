"""聊天和办事是同一条循环:一句话一次模型调用,手里一直有工具,每次请求的前半段逐字不变。

原先先花一次模型调用判断「这是聊天还是办事」:判成聊天就没有工具、只会说;判成办事又要先请模型写一份 Agent 配置,
做完再请它检查一遍。同一句话最多三四次串行调用,而且两条路的提示词不同,云端的前缀缓存次次作废。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.agent.toolbox import FIND_TOOL, Toolbox
from core.agent.turn import build_turn
from core.session_memory_facade import NOTES_HEADING, record_session_turn


def _tool(name, about="x"):
    return {"type": "function", "function": {"name": name, "description": about, "parameters": {"type": "object"}}}


class _Model:
    def __init__(self):
        self.asked = []

    async def chat_with_tools(self, messages, tools=None, **_):
        self.asked.append((json.loads(json.dumps(messages, default=str)), [t["function"]["name"] for t in tools or []]))
        return SimpleNamespace(content="好的", tool_calls=None, provider="p", model="m", tokens_used=1, success=True)

    chat = chat_with_tools

    async def chat_json(self, *_, **__):
        raise AssertionError("开口之前不该先问模型别的")

    def is_available(self):
        return True

    def classify_task(self, _):
        return "general"


class _Clawd:
    def _collect_tools(self):
        return [_tool("devices__list"), _tool("memory__recall"), _tool("academic__search")]

    async def _dispatch_tool_call(self, name, args):
        return {"success": True}


async def _say(*messages, session):
    from core.agent.kernel import AgentKernel
    from core.agent_factory import AgentFactory

    model = _Model()
    AgentKernel._instance = None
    kernel = AgentKernel()
    kernel._ensure_components()
    kernel._llm_router = kernel._planner._llm_router = model
    with (
        patch("core.agent_factory.get_agent_factory", return_value=AgentFactory(llm_router=model)),
        patch("core.openclawd.get_openclawd", return_value=_Clawd()),
    ):
        for message in messages:
            assert (await kernel.handle_message(message, session_id=session)).reply == "好的"
    AgentKernel._instance = None
    return model.asked


@pytest.mark.parametrize("message", ["你好呀", "用节点查时间", "帮我截图", "讲个故事"])
def test_every_sentence_is_one_call_with_tools_in_hand(message):
    asked = asyncio.run(_say(message, session=f"one-{uuid.uuid4().hex}"))
    assert len(asked) == 1, "一句话一次模型调用"
    messages, tools = asked[0]
    assert "devices__list" in tools and "memory__recall" in tools
    assert messages[0]["role"] == "system" and messages[-1]["content"].startswith(message)


def test_the_next_request_starts_with_the_last_one_word_for_word():
    first, second = asyncio.run(_say("你好呀", "帮我截图", session=f"one-{uuid.uuid4().hex}"))
    assert first[1] == second[1], "工具表不变"
    assert first[0][0] == second[0][0], "系统提示不变 —— 聊天和办事也一样"
    said = [m["content"] for m in second[0][1:-1]]
    assert said == ["你好呀", "好的"], "前面说过的话原样在历史里,不带当时的「此刻」"


def test_what_changes_every_turn_goes_last():
    context = [
        {"role": "system", "content": f"{NOTES_HEADING}\n- 称呼: 老丹"},
        {"role": "user", "content": "早"},
        {"role": "assistant", "content": "早"},
        {"role": "system", "content": "以前聊过的相关几条"},
    ]
    turn = build_turn("现在呢", context, soul="做人", agents_policy="做事")
    assert [m["role"] for m in turn] == ["system", "user", "assistant", "user"]
    head, tail = turn[0]["content"], turn[-1]["content"]
    assert "老丹" in head and "做人" in head and "做事" in head
    assert "现在是 " not in head and "以前聊过的相关几条" not in head
    assert tail.startswith("现在呢\n\n<此刻") and "现在是 " in tail and "以前聊过的相关几条" in tail


def test_the_history_window_moves_in_steps_so_the_prefix_stays_put():
    from core.session_manager import get_session_manager

    sid = f"win-{uuid.uuid4().hex}"

    async def talk():
        starts = []
        for i in range(60):
            await record_session_turn(
                conversation_session_id=sid, role="user" if i % 2 == 0 else "assistant", content=f"第{i}句"
            )
            starts.append(get_session_manager().get_window(sid)[0]["content"])
        return starts

    starts = asyncio.run(talk())
    moved = sum(a != b for a, b in zip(starts, starts[1:]))
    assert moved <= 3, f"60 句里窗口的开头动了 {moved} 次"


def test_rarely_used_tools_are_found_on_demand_and_stay():
    catalogue = [
        _tool("devices__list"),
        _tool("node__06__read"),
        _tool("academic__arxiv_search", "在 arXiv 找论文"),
        _tool("github__install", "装插件"),
    ]
    sid = f"box-{uuid.uuid4().hex}"
    box = Toolbox(catalogue, sid)
    before = [t["function"]["name"] for t in box.tools]
    assert before == ["devices__list", FIND_TOOL], "逐节点的包装和少用的都不直接列"
    found = box.find("找论文")
    assert "academic__arxiv_search" in [t["name"] for t in found["result"]["tools"]]
    after = [t["function"]["name"] for t in box.tools]
    assert after[: len(before)] == before and "academic__arxiv_search" in after, "只往后加"
    assert [t["function"]["name"] for t in Toolbox(catalogue, sid).tools] == after, "同一段对话里下一句还在"


def test_what_a_person_added_is_always_in_hand():
    names = [
        t["function"]["name"]
        for t in Toolbox([_tool("devices__list"), _tool("mcp__notes__add"), _tool("skill__shopping")]).tools
    ]
    assert names == ["devices__list", "mcp__notes__add", "skill__shopping"]


def test_when_it_spoke_or_acted_unprompted_the_turns_still_alternate_and_stay_in_order():
    """有的本地模型只收一人一句的历史;注意力循环会先开口、会连着说两句、会自己去做事。"""
    from core.agent.turn import _split, _with_gaps_marked
    from core.session_memory_facade import SELF_STARTED

    past = [
        {"role": "assistant", "content": "你 15:30 有个会"},
        {"role": "user", "content": "好"},
        {"role": "assistant", "content": "嗯"},
        {"role": "system", "content": SELF_STARTED + "查一下报错"},
        {"role": "assistant", "content": "少了个括号"},
    ]
    _, said, extra = _split(past)
    sent = _with_gaps_marked(said, "改了吗") + [{"role": "user", "content": "改了吗"}]
    assert [m["role"] for m in sent] == ["user", "assistant"] * (len(sent) // 2) + ["user"]
    assert extra == []
    texts = [m["content"] for m in sent if m["role"] == "assistant"]
    assert texts == ["你 15:30 有个会", "嗯", SELF_STARTED + "查一下报错", "少了个括号"]
