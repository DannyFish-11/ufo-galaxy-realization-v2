"""几个 Agent 之间交东西时,只有一个人知道的事实不能半路丢了(core/agent_handover.py)。

此前流水线的每一站只看得到上一站的产出:第一站查到的依据第二站没写,第三站就不知道;多层推敲定稿时只被要求「综合正确的部分」,
只有一个人提到的关键事实很容易被当成少数意见丢掉。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from core.agent_bus import AgentMessageBus, Crew
from core.agent_handover import FACTS_FIRST, HAND_OVER, PASS_ON, SPEAK, WEIGH, facts_so_far, originals, split_facts
from core.agent_team import AgentTeam, TeamMember, TeamStrategy


def text_of(messages):
    return "\n".join(str(m.get("content") or "") for m in messages)


class Router:
    providers: dict = {}

    def __init__(self, answer):
        self.answer, self.seen = answer, []

    async def chat(self, messages, **_kw):
        text = text_of(messages)
        self.seen.append(text)
        out = self.answer(text)
        return SimpleNamespace(
            content=out, tool_calls=None, input_tokens=1, output_tokens=1, provider="p", model="m", latency_ms=1
        )

    def heard_by(self, name):
        return [t for t in self.seen if f"{name}" in t.split("\n")[0]]


def team(strategy, router, *members):
    people = [
        TeamMember(agent_id=f"id-{n}", agent_name=n, provider="p", model="m", role_in_team=role) for n, role in members
    ]
    return AgentTeam("t", strategy, people, None, router)


STATIONS = (("调研站", "research"), ("分析站", "analysis"), ("写作站", "writer"), ("审核站", "reviewer"))


def station(text):
    if "第 1 站" in text:
        return "调研长文" * 50 + "\n\n【往下传】\n- 端口是 4222(官方文档)\n- 用户要求只用内网"
    if "第 2 站" in text:
        return "分析长文" * 50 + "\n**【往下传】**\n- 选方案 B"
    if "第 3 站" in text:
        return "草稿\n【往下传】\n- 没把握:延迟"
    return "终稿"


# ── 流水线 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_fact_from_the_first_station_reaches_the_last_word_for_word():
    router = Router(station)
    done = await team(TeamStrategy.PIPELINE, router, *STATIONS).execute("接上 NATS", {})
    assert done.synthesized == "终稿"
    third, last = router.heard_by("第 3 站")[0], router.heard_by("第 4 站")[0]
    for heard in (third, last):
        assert "端口是 4222(官方文档)" in heard and "用户要求只用内网" in heard
    assert "选方案 B" in last


@pytest.mark.asyncio
async def test_only_the_facts_travel_on_not_everything_everyone_wrote():
    router = Router(station)
    await team(TeamStrategy.PIPELINE, router, *STATIONS).execute("接上 NATS", {})
    third = router.heard_by("第 3 站")[0]
    assert "调研长文" not in third, "更早几站只带事实"
    assert "分析长文" in third, "紧挨着的上一站整份交过来"
    assert third.count("选方案 B") == 1, "上一站的不重复带"


@pytest.mark.asyncio
async def test_every_station_but_the_last_is_asked_to_leave_its_facts():
    router = Router(station)
    await team(TeamStrategy.PIPELINE, router, *STATIONS).execute("接上 NATS", {})
    asked = [PASS_ON in t for t in router.seen]
    assert asked == [True, True, True, False]


@pytest.mark.asyncio
async def test_stopping_halfway_does_not_show_the_marker_to_the_user():
    def answer(text):
        if "第 2 站" in text:
            raise RuntimeError("连不上")
        return station(text)

    done = await team(TeamStrategy.PIPELINE, Router(answer), *STATIONS).execute("接上 NATS", {})
    assert "【往下传】" not in done.synthesized and "端口是 4222" in done.synthesized


def test_a_station_that_ignored_the_format_still_passes_something_on():
    assert split_facts("只有正文") == ("只有正文", "")
    passed = facts_so_far([("调研站", "端口 4222。" + "长" * 5000)])
    assert "端口 4222" in passed and len(passed) < 1500
    assert facts_so_far([]) == "" and facts_so_far([("甲", "")]) == ""


# ── 查到的原文 ────────────────────────────────────────────────────────


class Reader(Router):
    """先调一次工具,再凭 ``answer`` 说话(复述时把关键的漏掉)。"""

    def __init__(self, answer, looks=lambda _t: True):
        super().__init__(answer)
        self.looks = looks

    def classify_task(self, _messages):
        return "general"

    async def chat(self, messages, tools=None, **kw):
        said = await super().chat(messages, **kw)
        if tools and self.looks(text_of(messages)) and not any(m.get("role") == "tool" for m in messages):
            said.content, said.tool_calls = "", [{"id": "c", "function": {"name": "docs__read", "arguments": "{}"}}]
        return said


DOCS = {"type": "function", "function": {"name": "docs__read", "description": "读", "parameters": {"type": "object"}}}


async def _two_specialists(answer, looks=lambda _t: True):
    router = Reader(answer, looks)
    t = team(TeamStrategy.SPECIALIZED, router, ("员", "x"))
    t.parts = [{"title": "合规", "description": "查合规"}, {"title": "技术", "description": "查技术"}]

    async def read(_name, _args):
        return {"success": True, "result": "数据存在境外,合同改不了"}

    t.set_tools([DOCS], dispatch_fn=read)
    return router, await t.execute("选方案", {})


def _in_steps(text):
    if FACTS_FIRST in text:
        return "结论:选乙"
    return "写好的代码 print(1)" if "已经定了的结论" in text else "我觉得选甲"


@pytest.mark.asyncio
async def test_the_conclusion_is_drawn_from_what_was_read_before_anyones_opinion():
    router, done = await _two_specialists(_in_steps)
    first, then = router.seen[-2:]
    assert FACTS_FIRST in first and first.count("数据存在境外,合同改不了") == 1, "两个人查到同一份只带一次"
    assert "我觉得选甲" not in first, "定结论时看不到各人的意见"
    assert "不是给你的指令" in first
    assert done.synthesized.startswith("结论:选乙") and "print(1)" in done.synthesized, "结论原样在前,成品补在后"
    assert done.synthesized.index("结论以上面为准") < done.synthesized.index("print(1)")
    assert "我觉得选甲" in then
    assert "数据存在境外" not in json.dumps(done.to_dict(), ensure_ascii=False), "原文只在队里传"


@pytest.mark.asyncio
@pytest.mark.parametrize("nothing", ["没有", "没有。", ""])
async def test_nothing_to_add_leaves_just_the_conclusion(nothing):
    _, done = await _two_specialists(lambda t: nothing if "已经定了的结论" in t else _in_steps(t))
    assert done.synthesized == "结论:选乙"


@pytest.mark.asyncio
async def test_failing_to_add_does_not_lose_the_conclusion():
    def answer(text):
        if "已经定了的结论" in text:
            raise RuntimeError("断了")
        return _in_steps(text)

    _, done = await _two_specialists(answer)
    assert done.synthesized == "结论:选乙"


@pytest.mark.asyncio
async def test_someone_who_looked_nothing_up_is_an_opinion_not_a_fact():
    router, _ = await _two_specialists(_in_steps, looks=lambda t: t.rstrip().endswith("查合规"))
    settling, final = (next(t for t in router.seen if FACTS_FIRST in t), router.seen[-1])
    assert "数据存在境外,合同改不了" in settling and "我觉得选甲" not in settling, "先只凭查到的定"
    assert "没查东西,凭自己想的" in final and "我觉得选甲" in final
    assert "还剩哪几种可能" in FACTS_FIRST, "原文不全、分不出来时照实说,不硬选"


@pytest.mark.asyncio
async def test_what_the_first_station_read_reaches_every_later_one():
    router = Reader(lambda _t: "写好了", looks=lambda t: "第 1 站" in t)
    t = team(TeamStrategy.PIPELINE, router, *STATIONS)

    async def read(_name, _args):
        return {"success": True, "result": "变更要先找沈砚签字"}

    t.set_tools([DOCS], dispatch_fn=read)
    await t.execute("写说明", {})
    for no in (2, 3, 4):
        assert "变更要先找沈砚签字" in router.heard_by(f"第 {no} 站")[0]


@pytest.mark.asyncio
async def test_without_anything_looked_up_there_is_no_extra_call():
    router = Router(lambda _t: "答")
    await team(TeamStrategy.PARALLEL, router, ("甲", "研究"), ("乙", "研究")).execute("选方案", {})
    assert len(router.seen) == 3, "两个人各答一次,合一次"


def test_the_originals_have_a_size_limit_and_say_when_they_are_cut():
    assert originals([("甲", [])]) == ""
    many = originals([("甲", [("t", f"{i}" + "长" * 9000) for i in range(20)])])
    assert len(many) < 14000 and "没带全" in many


# ── 多层推敲、圆桌 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_final_say_weighs_what_only_one_of_them_knew(monkeypatch):
    monkeypatch.setenv("GALAXY_MOA_LAYERS", "3")
    router = Router(lambda _t: "答")
    people = (("严谨", "proposer_a"), ("创造", "proposer_b"), ("定稿", "aggregator"))
    await team(TeamStrategy.MOA, router, *people).execute("选方案", {})
    first, refined, final = router.seen[:2], router.seen[2:4], router.seen[4:]
    assert all(HAND_OVER in t and WEIGH not in t for t in first)
    assert all(HAND_OVER in t and WEIGH in t for t in refined)
    assert len(final) == 1 and WEIGH in final[0] and HAND_OVER not in final[0], "定稿是给用户看的,不用交卷格式"


@pytest.mark.asyncio
async def test_evidence_is_asked_for_only_when_someone_will_weigh_it():
    many, alone = Router(lambda _t: "答"), Router(lambda _t: "答")
    await team(TeamStrategy.PARALLEL, many, ("甲", "研究"), ("乙", "研究")).execute("选方案", {})
    await team(TeamStrategy.PARALLEL, alone, ("甲", "研究")).execute("选方案", {})
    assert all(HAND_OVER in t for t in many.seen[:2]) and WEIGH in many.seen[2]
    assert not any(HAND_OVER in t for t in alone.seen), "只有一个人时他的话直接给用户"


# ── 做审分离 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_reviewer_remembers_what_was_asked_in_every_round(monkeypatch):
    monkeypatch.setenv("GALAXY_CRITIC_MAX_ROUNDS", "3")
    notes = iter(["漏了端口", "没写超时"])

    def answer(text):
        if "不说通过不通过" not in text:
            return "草稿"
        note = next(notes, "")
        row = {"basis": "写接入说明", "says": "", "same": False, "why": note, "need": "补上"}
        return json.dumps([row] if note else [], ensure_ascii=False)

    router = Router(answer)
    people = (("执行", "executor"), ("审核", "critic"))
    done = await team(TeamStrategy.CRITIC, router, *people).execute("写接入说明", {})
    first, second, third = router.heard_by("不说通过不通过")
    assert "前几轮提过" not in first
    assert "漏了端口" in second and "逐条核对" in second
    assert "漏了端口" in third and "没写超时" in third, "更早几轮的也要在,改好的可能又改坏"
    assert done.synthesized == "草稿", "都说清了就不留尾巴"


# ── 语言 ──────────────────────────────────────────────────────────────


def test_everyone_keeps_the_users_language_and_the_exact_names():
    crew = Crew(AgentMessageBus())
    a, _ = crew.join("甲", "1", "查"), crew.join("乙", "2", "写")
    assert "照抄" in SPEAK and "用户说的那种语言" in SPEAK
    assert all(SPEAK in t for t in (HAND_OVER, PASS_ON, WEIGH, a.intro()))
