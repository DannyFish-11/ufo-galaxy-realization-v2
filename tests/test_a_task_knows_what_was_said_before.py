"""派给 Agent 办的事,要知道这段对话前面说过什么。

真后端实测:先说「帮我写一条短信告诉小王……」,再说「把刚才那条再改短一点」,第二句走任务链路,整轮四次模型
调用里没有一处出现「小王」。同一次还看到:工具表在提示词里又抄了一遍(一万五千字);兜底模板拿拼了工作
规范的全文去匹配关键词,于是什么任务都成了「数据分析 Agent,只输出 JSON」。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from core.agent.execution_planner import ExecutionPlan, ExecutionPlanner
from core.agent.intent_router import IntentMode, IntentResult
from core.agent.task_context import EARLIER_KEY, MAX_CHARS_PER_TURN, task_context
from core.agent_factory import AGENT_TEMPLATES, AgentFactory
from core.session_memory_facade import record_session_turn


class _Router:
    """记下每次调用收到的消息;生成配置那一步答不出合格的配置(逼它走兜底模板)。"""

    def __init__(self):
        self.asked = []

    async def chat_json(self, messages, **_):
        return {"不合格": True}

    async def chat(self, messages, **_):
        self.asked.append(messages)
        return SimpleNamespace(content="好的", tool_calls=None, provider="p", model="m", tokens_used=1, success=True)

    async def chat_with_tools(self, messages, **kw):
        return await self.chat(messages, **kw)

    def classify_task(self, _):
        return "general"


@pytest.fixture
def session():
    sid = f"sess-earlier-{uuid.uuid4().hex}"

    async def talk():
        await record_session_turn(conversation_session_id=sid, role="user", content="写条短信告诉小王会议改到三点")
        await record_session_turn(conversation_session_id=sid, role="assistant", content="小王,会议改到下午三点了。")

    asyncio.run(talk())
    return sid


def _plan(session, message="把刚才那条再改短一点"):
    return ExecutionPlan(
        message=message,
        session_id=session,
        intent=IntentResult(mode=IntentMode.TASK_EXECUTE),
        soul_policy="遵守规范。分析数据时要谨慎。",
        agents_policy="接收任务,分析任务,执行。",
        tool_schemas=[{"type": "function", "function": {"name": "tool_only_sent_as_tool", "description": "x"}}],
    )


def _seen(router):
    return json.dumps(router.asked[0], ensure_ascii=False)


def test_a_single_agent_sees_the_earlier_turns_and_no_second_copy_of_the_tools(session):
    router = _Router()
    result = asyncio.run(ExecutionPlanner(llm_router=router)._run_single_agent(_plan(session), [], []))
    seen = _seen(router)
    assert "写条短信告诉小王" in seen and "会议改到下午三点了" in seen
    assert "tool_only_sent_as_tool" not in seen, "工具单独传给模型,提示词里不再抄一遍"
    assert result.auto_agent_template == "coordinator"
    assert router.asked[0][0]["content"].startswith(
        "你负责把用户交代的事办成"
    ), "兜底模板要按用户的话选,不能被工作规范里的「分析」「数据」带偏"


@pytest.mark.parametrize("strategy", ["parallel", "swarm", "pipeline"])
def test_every_member_of_a_team_sees_the_earlier_turns(session, strategy):
    from core.agent_team import AgentTeam, TeamMember, TeamStrategy

    router = _Router()
    members = [
        TeamMember(agent_id=f"m{i}", agent_name=f"m{i}", provider="p", model="m", role_in_team="worker")
        for i in range(2)
    ]
    team = AgentTeam(
        team_id="t", strategy=TeamStrategy(strategy), members=members, agent_factory=None, llm_router=router
    )
    asyncio.run(team.execute("把刚才那条再改短一点", task_context(soul="守规矩", session_id=session)))
    assert _seen(router).count("写条短信告诉小王") == 1


def test_long_turns_are_cut_and_a_new_conversation_has_none(session):
    asyncio.run(record_session_turn(conversation_session_id=session, role="user", content="长" * 5000))
    said = task_context(session_id=session)[EARLIER_KEY]
    assert len(said[-1]) < MAX_CHARS_PER_TURN + 20
    assert EARLIER_KEY not in task_context(session_id="sess-brand-new")


def test_templates_in_force_answer_people_rather_than_machines():
    factory = AgentFactory(None)
    for name in AGENT_TEMPLATES:
        prompt = factory.create_from_template(name).config.system_prompt
        assert "JSON" not in prompt, f"{name}:没有代码解析它,用户会直接看到一坨 JSON"


def test_notes_added_by_the_machine_do_not_choose_the_agent():
    planner = ExecutionPlanner(llm_router=None)
    intent = IntentResult(mode=IntentMode.TASK_EXECUTE)
    said = "把刚才那条再改短一点\n\n[Multimodal context: device=unknown]"
    assert planner._auto_select_template(said, intent) == "coordinator"
