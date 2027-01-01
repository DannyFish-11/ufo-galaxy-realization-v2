"""内部的消息总线(core/agent_bus.py):一起干活的几个 Agent 干到一半说得上话。

此前只发不收:分裂时往总线上放任务和结果,正式代码里没有一处去取;组队的几个人各干各的,谁也不知道同事在做什么。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core import agent_bus
from core.agent.react_loop import run_react_tool_loop
from core.agent_bus import CALL_TOOL, SEND_TOOL, WAIT_TOOL, AgentMessageBus, Crew
from core.agent_factory import AgentFactory
from core.agent_team import AgentTeam, TeamMember, TeamStrategy


def call(tool, **args):
    return {"id": f"c_{tool}", "function": {"name": tool, "arguments": json.dumps(args, ensure_ascii=False)}}


def says(content="", *calls):
    return SimpleNamespace(content=content, tool_calls=list(calls), input_tokens=1, output_tokens=1)


def text_of(messages):
    return "\n".join(str(m.get("content") or "") for m in messages)


def crew_of(*names):
    crew = Crew(AgentMessageBus())
    return crew, [crew.join(n, f"id-{n}", f"做{n}的事") for n in names]


# ── 小组本身 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_message_reaches_the_named_colleague_and_nobody_else():
    crew, (a, b, c) = crew_of("甲", "乙", "丙")
    assert (await a.dispatch(SEND_TOOL, {"to": "乙", "text": "端口是 4222"}))["success"]
    assert "「甲」说:端口是 4222" in b.inbox()
    assert b.inbox() == "" and c.inbox() == "" and a.inbox() == ""
    assert crew.log == [{"from": "甲", "to": "乙", "text": "端口是 4222"}]


@pytest.mark.asyncio
async def test_a_wrong_name_says_who_there_is():
    _, (a, _b) = crew_of("甲", "乙")
    out = await a.dispatch(SEND_TOOL, {"to": "老王", "text": "在吗"})
    assert not out["success"] and "乙" in out["error"]


@pytest.mark.asyncio
async def test_whoever_finishes_leaves_the_conclusion_for_the_rest():
    _, (a, b, c) = crew_of("甲", "乙", "丙")
    await b.leave("NATS 最快")
    assert "「乙」做完了,他的结论:NATS 最快" in a.inbox()
    late = await c.dispatch(SEND_TOOL, {"to": "乙", "text": "你选哪个?"})
    assert "已经做完" in late["result"] and "NATS 最快" in late["result"]
    await c.leave("模型连不上", ok=False)
    assert "没做成:模型连不上" in a.inbox()


@pytest.mark.asyncio
async def test_waiting_ends_as_soon_as_a_message_arrives():
    _, (a, b) = crew_of("甲", "乙")
    waiting = asyncio.create_task(a.dispatch(WAIT_TOOL, {"for_what": "乙的数"}))
    await asyncio.sleep(0)
    await b.dispatch(SEND_TOOL, {"to": "甲", "text": "42"})
    assert (await asyncio.wait_for(waiting, 1))["result"].startswith("来消息了")
    assert "42" in a.inbox()


@pytest.mark.asyncio
async def test_nobody_waits_forever_for_each_other():
    _, (a, b) = crew_of("甲", "乙")
    first = asyncio.create_task(a.dispatch(WAIT_TOOL, {}))
    await asyncio.sleep(0)
    out = await asyncio.wait_for(b.dispatch(WAIT_TOOL, {}), 1)
    assert "都在等" in out["result"]
    await b.leave("做完了")
    assert (await asyncio.wait_for(first, 1))["result"].startswith("来消息了")
    a.inbox()
    assert "都做完了" in (await asyncio.wait_for(a.dispatch(WAIT_TOOL, {}), 1))["result"]


@pytest.mark.asyncio
async def test_waiting_gives_up_after_a_while(monkeypatch):
    monkeypatch.setattr(agent_bus, "MAX_WAIT_S", 0.05)
    _, (a, _b) = crew_of("甲", "乙")
    assert "没有消息" in (await a.dispatch(WAIT_TOOL, {}))["result"] and a.waiting is False


def test_someone_working_alone_gets_none_of_this():
    _, (a,) = crew_of("甲")
    assert a.tools == [] and a.intro() == ""


# ── 和工具循环接在一起 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_question_that_lands_while_answering_gets_one_more_turn():
    _, (a, b) = crew_of("甲", "乙")
    seen = []

    async def model(messages):
        seen.append(text_of(messages))
        if len(seen) == 1:
            await b.dispatch(SEND_TOOL, {"to": "甲", "text": "你的数含税吗?"})
            return says("结论:100")
        return says("结论:100,含税")

    out = await run_react_tool_loop(
        messages=[], llm_call=model, dispatch_tool=a.dispatch, max_iterations=5, inbox=a.inbox
    )
    assert out.final_response.content == "结论:100,含税" and "含税吗" in seen[1]


@pytest.mark.asyncio
async def test_a_colleague_finishing_does_not_cost_an_extra_turn():
    _, (a, b) = crew_of("甲", "乙")

    async def model(messages):
        await b.leave("我好了")
        return says("结论")

    out = await run_react_tool_loop(
        messages=[], llm_call=model, dispatch_tool=a.dispatch, max_iterations=5, inbox=a.inbox
    )
    assert out.iterations == 1


# ── 组队、分裂:真的走到 ────────────────────────────────────────────


class _Router:
    """两个人:编码专家要研究专家查到的端口才写得出来。"""

    def __init__(self):
        self.tools_seen = []

    def classify_task(self, _messages):
        return "general"

    async def chat(self, messages, tools=None, **_):
        said = text_of(messages)
        if "分解为 2-5 个" in said:
            parts = [
                {"title": "查端口", "description": "查 NATS 默认端口", "role": "researcher"},
                {"title": "写配置", "description": "写出连接串", "role": "coder"},
            ]
            return says(json.dumps(parts, ensure_ascii=False))
        if "各方回答" in said:
            return says("综合:" + said)
        self.tools_seen.append([t["function"]["name"] for t in tools or []])
        if "你是「编码专家-2」" in said:
            if "4222" in said:
                return says("nats://host:4222")
            return says("", call(WAIT_TOOL, for_what="端口"))
        if "已送到" not in said:
            return says("", call(SEND_TOOL, to="编码专家-2", text="端口是 4222"))
        return says("查到了 4222")


@pytest.mark.asyncio
async def test_specialists_in_a_team_hand_each_other_what_they_need(monkeypatch, tmp_path):
    monkeypatch.setattr(AgentFactory, "STATE_FILE", str(tmp_path / "s.json"))
    monkeypatch.setattr(
        "core.agent_team._rank_cloud_brains", lambda *a, **k: [SimpleNamespace(provider="p", model="m")]
    )
    factory, router = AgentFactory(), _Router()
    before = set(factory.message_bus._queues)
    team = AgentTeam("t", TeamStrategy.SPECIALIZED, [], factory, router)
    used = []

    async def do(name, args):
        used.append(name)
        return {"success": True, "result": "ok"}

    team.set_tools([{"type": "function", "function": {"name": "web__search"}}], dispatch_fn=do)
    out = await asyncio.wait_for(team.execute("配好 NATS"), 5)

    assert "nats://host:4222" in out.member_results[1].result
    assert out.to_dict()["messages"] == [{"from": "研究专家-1", "to": "编码专家-2", "text": "端口是 4222"}]
    assert all(names == ["web__search", SEND_TOOL, WAIT_TOOL, CALL_TOOL] for names in router.tools_seen)
    assert used == [] and set(factory.message_bus._queues) == before, "说话不走外面的工具;用完信箱收走"


@pytest.mark.asyncio
async def test_children_of_a_split_agent_can_talk_too(monkeypatch, tmp_path):
    monkeypatch.setattr(AgentFactory, "STATE_FILE", str(tmp_path / "s.json"))

    class Router:
        async def chat_with_tools(self, messages, tools=None, **_):
            said = text_of(messages)
            if "-子代1」。" in said:
                if "已送到" in said:
                    return says("一号做完")
                other = next(t for t in tools if t["function"]["name"] == SEND_TOOL)
                name = other["function"]["parameters"]["properties"]["to"]["enum"][0]
                return says("", call(SEND_TOOL, to=name, text="暗号是 芝麻"))
            return says("二号拿到 芝麻") if "芝麻" in said else says("", call(WAIT_TOOL, for_what="暗号"))

    factory = AgentFactory(llm_router=Router())
    boss = factory.create_from_template("doer")
    boss.config.split_threshold, boss.config.max_depth = 1, 2
    boss.task_queue = [{"description": "一"}]
    out = await asyncio.wait_for(factory.execute_agent_task(boss.id, {"description": "二"}), 20)
    assert out["strategy"] == "split_and_parallel" and out["success_count"] == 2
    assert "二号拿到 芝麻" in json.dumps(out, ensure_ascii=False)


@pytest.mark.asyncio
async def test_the_main_path_gives_tools_to_those_who_each_do_their_own_part(monkeypatch):
    """主路上组的队此前一件工具都没有;选到 moa 时更是悄悄退成一个人。"""
    from core.agent.execution_planner import ExecutionPlan, ExecutionPlanner, IntentResult
    from core.agent_team import TeamManager, TeamResult

    ran = {}

    async def fake(self, team_id, *_a, **_k):
        team = self.teams[team_id]
        ran[team.strategy.value] = bool(team._tools and team._dispatch_fn)
        return TeamResult(team_id, team.strategy.value, "x", [], "")

    monkeypatch.setattr(TeamManager, "execute_team", fake)
    planner = ExecutionPlanner()
    plan = ExecutionPlan(message="组队做这件事", intent=IntentResult(mode="agent"))
    for strategy in ("specialized", "pipeline", "parallel", "swarm", "moa"):
        await planner._dispatch(plan, strategy, [], [])
    assert ran == {"specialized": True, "pipeline": True, "parallel": False, "swarm": False, "moa": False}


@pytest.mark.asyncio
async def test_a_member_whose_model_never_answered_did_not_do_its_part():
    """路由器一个模型都没调通时回的是一句说明:此前被当成成员的回答,拿去综合。"""

    class Down:
        async def chat(self, **_):
            return SimpleNamespace(content="还没有可用的 AI 服务", provider="none", input_tokens=0, output_tokens=0)

    member = TeamMember("a", "n", "p", "m", "w")
    out = await AgentTeam("t", TeamStrategy.PARALLEL, [member], None, Down()).execute("x")
    assert not out.success and out.member_results[0].result == ""
    assert "还没有可用的 AI 服务" in out.synthesized, "人看得到为什么"
