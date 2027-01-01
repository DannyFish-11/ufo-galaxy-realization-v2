"""干到一半发现活比想的大:再叫一个人来(``crew__call_in``);有人闲着就让他接,做完的人就走,总人数有上限。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core import agent_team
from core.agent_bus import CALL_TOOL, SEND_TOOL, WAIT_TOOL
from core.agent_factory import AgentFactory, AgentState
from core.agent_team import AgentTeam, TeamStrategy
from core.control_plane import _globals
from core.control_plane.audit_ledger import AuditLedger


def call(tool, **args):
    return {"id": f"c_{tool}", "function": {"name": tool, "arguments": json.dumps(args, ensure_ascii=False)}}


def says(content="", *calls):
    return SimpleNamespace(content=content, tool_calls=list(calls), input_tokens=1, output_tokens=1)


class Router:
    """``play(名字, 说过的, 工具)`` 替模型说话。"""

    def __init__(self, play):
        self.play = play

    def classify_task(self, _messages):
        return "general"

    async def chat(self, messages, tools=None, **_):
        said = "\n".join(str(m.get("content") or "") for m in messages)
        if "各方回答" in said:
            return says("综合:" + said)
        await asyncio.sleep(0)
        who = said.split("你是「")[1].split("」")[0]
        return await self.play(who, said, {t["function"]["name"]: t["function"] for t in tools or []})


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setattr(AgentFactory, "STATE_FILE", str(tmp_path / "s.json"))
    monkeypatch.setattr(agent_team, "_rank_cloud_brains", lambda *a, **k: [SimpleNamespace(provider="p", model="m")])
    ledger = AuditLedger()
    monkeypatch.setattr(_globals, "_audit_ledger", ledger)

    async def go(play, *titles, limit=5):
        factory = AgentFactory()
        team = AgentTeam("t", TeamStrategy.SPECIALIZED, [], factory, Router(play))
        team.parts = [{"title": t, "description": f"做{t}", "role": "researcher"} for t in titles]
        try:
            out = await asyncio.wait_for(team.execute("整件事"), limit)
        finally:
            await asyncio.sleep(0)
            gone = {a.state for a in factory.agents.values()}
            assert gone == {AgentState.TERMINATED}, "叫来的人做完都走了"
        return out, [e.payload for e in ledger.query() if e.payload.get("action") == "scale_up"]

    return go


PART = {"title": "查价格", "description": "把三家的价格查出来", "role": "researcher"}


@pytest.mark.asyncio
async def test_a_busy_team_gets_one_more_pair_of_hands(run):
    at_work = asyncio.Event()

    async def play(who, said, tools):
        if who == "研究专家-3":
            at_work.set()
            assert "整件事" in said and "「研究专家-3」" in said and "做甲" in said, "新来的知道整件事和同事都有谁"
            return says("三家价格是 1、2、3")
        if who == "研究专家-1":
            if "三家价格是" in said:
                return says("最便宜的是第一家")
            if "来了,已经开始做" in said:
                assert "研究专家-3" in tools[SEND_TOOL]["parameters"]["properties"]["to"]["enum"]
                return says("", call(WAIT_TOOL, for_what="价格"))
            return says("", call(CALL_TOOL, **PART))
        await at_work.wait()
        return says("乙做完")

    out, grew = await run(play, "甲", "乙")
    assert [r.member.agent_name for r in out.member_results] == ["研究专家-1", "研究专家-2", "研究专家-3"]
    assert "最便宜的是第一家" in out.member_results[0].result and "三家价格是" in out.synthesized
    assert grew[0]["added"] == ["研究专家-3"] and grew[0]["team_size_after"] == 3, "记下来的是真叫来的那个人"


@pytest.mark.asyncio
async def test_someone_idle_takes_it_before_anyone_new_is_called(run):
    async def play(who, said, tools):
        if who == "研究专家-2":
            return says("价格是 1") if "查价格" in said else says("", call(WAIT_TOOL, for_what="甲的数"))
        if "正闲着等消息" in said:
            return says("甲做完") if "已送到" in said else says("", call(SEND_TOOL, to="研究专家-2", text="去查价格"))
        await asyncio.sleep(0.05)
        return says("", call(CALL_TOOL, **PART))

    out, grew = await run(play, "甲", "乙")
    assert len(out.member_results) == 2 and grew == []
    assert "价格是 1" in out.member_results[1].result


@pytest.mark.asyncio
async def test_calling_more_and_more_people_stops_somewhere(run, monkeypatch):
    monkeypatch.setattr(agent_team, "MAX_PEOPLE", 4)
    refused = []

    async def play(who, said, tools):
        if "来了,已经开始做" in said or "不能再加" in said:
            refused.extend([who] if "不能再加" in said else [])
            return says(f"{who} 做完")
        return says("", call(CALL_TOOL, **PART))

    out, grew = await run(play, "甲", "乙")
    assert len(out.member_results) == 4 and len(grew) == 2 and refused


@pytest.mark.asyncio
async def test_stopping_the_team_stops_those_called_in_too(run):
    stopped = []

    async def play(who, said, tools):
        if who == "研究专家-1" and "来了,已经开始做" not in said:
            return says("", call(CALL_TOOL, **PART))
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append(who)
            raise

    with pytest.raises(asyncio.TimeoutError):
        await run(play, "甲", "乙", limit=0.3)
    assert sorted(stopped) == ["研究专家-1", "研究专家-2", "研究专家-3"]
