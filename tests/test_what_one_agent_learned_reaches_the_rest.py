"""几个 Agent 之间交东西时,只有一个人知道的事实不能半路丢了(core/agent_handover.py)。

此前流水线的每一站只看得到上一站的产出:第一站查到的依据第二站没写,第三站就不知道;多层推敲定稿时只被要求「综合正确的部分」,
只有一个人提到的关键事实很容易被当成少数意见丢掉。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from core.agent_bus import AgentMessageBus, Crew
from core.agent_handover import HAND_OVER, PASS_ON, SPEAK, WEIGH, facts_so_far, split_facts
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
        if "独立审核者" not in text:
            return "草稿"
        note = next(notes, "")
        return json.dumps({"verdict": "revise" if note else "pass", "feedback": note}, ensure_ascii=False)

    router = Router(answer)
    people = (("执行", "executor"), ("审核", "critic"))
    done = await team(TeamStrategy.CRITIC, router, *people).execute("写接入说明", {})
    first, second, third = router.heard_by("独立审核者")
    assert "前几轮提过" not in first
    assert "漏了端口" in second and "逐条核对" in second
    assert "漏了端口" in third and "没写超时" in third, "更早几轮的也要在,改好的可能又改坏"
    assert done.synthesized == "草稿", "通过了就不留审核备注"


# ── 语言 ──────────────────────────────────────────────────────────────


def test_everyone_keeps_the_users_language_and_the_exact_names():
    crew = Crew(AgentMessageBus())
    a, _ = crew.join("甲", "1", "查"), crew.join("乙", "2", "写")
    assert "照抄" in SPEAK and "用户说的那种语言" in SPEAK
    assert all(SPEAK in t for t in (HAND_OVER, PASS_ON, WEIGH, a.intro()))
