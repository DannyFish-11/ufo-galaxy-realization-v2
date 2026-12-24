"""主线把门面路由器交给组队:此前一说「团队 / 并行」就回「'UnifiedLLMRouter' object has no attribute 'providers'」。"""

from __future__ import annotations

import asyncio

import pytest

from core.agent.execution_planner import wants_a_team
from core.agent_team import MemberResult, TeamManager, TeamMember, TeamResult
from core.unified.llm_router import UnifiedLLMRouter


def _member():
    return TeamMember(agent_id="a", agent_name="n", provider="p", model="m", role_in_team="worker")


def test_a_team_picks_its_members_through_the_facade_router():
    router = UnifiedLLMRouter()
    manager = TeamManager(llm_router=router)
    assert manager._router is router.get_execution_backend()
    for strategy in ("critic", "pipeline", "specialized", "swarm", "parallel", "moa"):
        team = asyncio.run(manager.create_team(strategy=strategy, task_hint="比较三种方案"))
        assert team.strategy.value == strategy


@pytest.mark.parametrize(
    "oks,answer,expect", [([True, False], "好", True), ([False], "好", False), ([True], "", False)]
)
def test_a_team_result_says_whether_it_worked(oks, answer, expect):
    members = [MemberResult(member=_member(), result="r", success=ok) for ok in oks]
    out = TeamResult(team_id="t", strategy="parallel", task="x", member_results=members, synthesized=answer)
    assert out.success is expect


@pytest.mark.parametrize(
    "said,team",
    [
        ("让所有设备同时报告一下状态,多设备并行", False),  # 几台设备同时做:一个 Agent 用设备工具排
        ("在手机和手表上并行提醒我", False),
        ("组个团队帮我并行调研三种协议", True),
        ("用一个团队把这台手机的方案评一遍", True),
        ("帮我把三个角度并行分析一下", True),
    ],
)
def test_doing_things_on_several_devices_at_once_is_not_asking_for_a_team(said, team):
    assert wants_a_team(said) is team
