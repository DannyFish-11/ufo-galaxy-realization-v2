"""办一件简单的事:先请模型写一份 Agent 配置、再干活、再审一遍 —— 三次依次等。现在只有干活那几轮,边说边流出。

审一遍仍然在:没动手就说完了、有哪一步没成、步子多容易漏的,才值得多等那一次。
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.agent.execution_planner import ExecutionPlan, ExecutionPlanner
from core.agent.intent_router import IntentMode, IntentResult
from core.agent_factory import AgentFactory, worth_checking
from core.llm_stream import TokenStream, use_stream


class _Router:
    """按剧本回答。``("tool", 名字)`` 是要调工具,字符串是要说的话;要流就边说边流。"""

    def __init__(self, *script):
        self.script = list(script)
        self.kinds = []

    def _say(self, said, stream):
        if isinstance(said, tuple):
            call = {"id": f"c{len(self.kinds)}", "function": {"name": said[1], "arguments": "{}"}}
            if stream is not None:
                stream.feed("我来看一下。")
            return SimpleNamespace(content="我来看一下。", tool_calls=[call], provider="p", model="m")
        if stream is not None:
            stream.feed(said)
        return SimpleNamespace(content=said, tool_calls=None, provider="p", model="m")

    async def chat_with_tools(self, messages, tools=None, stream=None, **_):
        self.kinds.append("work")
        return self._say(self.script.pop(0), stream)

    async def chat(self, *_, messages=None, **__):
        self.kinds.append("check")
        return SimpleNamespace(content=json.dumps(self.script.pop(0)))

    async def chat_json(self, *_, **__):
        raise AssertionError("办一件事之前不该先请模型写一份 Agent 配置")


class _Clawd:
    def __init__(self, ok=True):
        self.ok = ok

    def _collect_tools(self):
        return []

    async def _dispatch_tool_call(self, name, args):
        return {"success": True, "result": "晴"} if self.ok else {"success": False, "error": "没有权限"}


def _run(router, *, ok=True):
    factory = AgentFactory(llm_router=router)
    shown = []
    sink = TokenStream(shown.append, on_reset=shown.clear)
    plan = ExecutionPlan(
        message="看看明天天气", intent=IntentResult(mode=IntentMode.TASK_EXECUTE), session_id="s-simple"
    )

    async def go():
        with use_stream(sink):
            return await ExecutionPlanner(llm_router=router)._run_single_agent(plan, [], [])

    with (
        patch("core.agent_factory.get_agent_factory", return_value=factory),
        patch("core.openclawd.get_openclawd", return_value=_Clawd(ok)),
    ):
        return asyncio.run(go()), "".join(shown)


def test_one_tool_then_the_answer_is_two_calls_and_the_answer_streams():
    router = _Router(("tool", "weather"), "明天晴。")
    result, shown = _run(router)
    assert router.kinds == ["work", "work"]
    assert result.success and result.reply == "明天晴。"
    assert shown == "明天晴。", "动手之前的过场话要作废,只留最终回答"


def test_nobody_reviews_the_answer_unless_asked_to():
    router = _Router(("tool", "weather"), "没查到,没有权限。")
    result, _ = _run(router, ok=False)
    assert router.kinds == ["work", "work"], "默认不再多问一次「你答得对不对」"
    assert result.reply == "没查到,没有权限。"


def test_with_review_on_a_failed_step_is_looked_over_and_the_first_wording_is_withdrawn(monkeypatch):
    monkeypatch.setenv("GALAXY_AGENT_REFLECTION", "1")
    router = _Router(
        ("tool", "weather"), "明天晴。", {"sufficient": False, "critique": "没查到就别说"}, "没查到,没有权限。"
    )
    result, shown = _run(router, ok=False)
    assert router.kinds == ["work", "work", "check", "work"]
    assert result.reply == shown == "没查到,没有权限。"


@pytest.mark.parametrize(
    "answer, records, worth",
    [
        ("做好了", [SimpleNamespace(error=None)], False),
        ("做好了", [], True),
        ("  ", [SimpleNamespace(error=None)], True),
        ("做好了", [SimpleNamespace(error=None), SimpleNamespace(error="超时")], True),
        ("做好了", [SimpleNamespace(error=None)] * 4, True),
    ],
)
def test_what_is_worth_a_second_look(answer, records, worth):
    assert worth_checking(answer, records) is worth


def test_agents_whose_words_go_to_another_agent_do_not_stream():
    router = _Router("子任务做完了", {"sufficient": True, "critique": ""})
    factory = AgentFactory(llm_router=router)
    agent = factory.create_from_template("doer")
    shown = []

    async def go():
        with use_stream(TokenStream(shown.append)):
            return await factory.execute_agent_task(agent.id, {"description": "做一半"})

    with patch("core.openclawd.get_openclawd", return_value=_Clawd()):
        asyncio.run(go())
    assert shown == []
