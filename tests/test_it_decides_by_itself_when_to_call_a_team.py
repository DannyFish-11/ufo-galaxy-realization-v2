"""要不要叫几个人一起做、用哪种方式,由看得懂意思的主智能体定(core/team_tool.py)。

此前只认话里的几个词:「给团队写封邮件」会叫来一队人,「多找几个人分头查」却没人来。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core import carry_on, team_tool
from core.agent.multimodal_messages import build_user_message_content
from core.agent.toolbox import Toolbox
from core.agent_factory import AgentFactory
from core.agent_team import TeamStrategy
from core.collaboration_mode_policy import TEAM_MODES, select_collaboration_mode, wants_a_team
from core.human_wait import run_within
from core.openclawd import get_openclawd
from core.schemas.multimodal import MultiModalContext, MultiModalImage

PARTS = [
    {"title": "查端口", "description": "查清默认端口", "role": "researcher"},
    {"title": "写连接串", "description": "写好连接串", "role": "coder"},
]


def text_of(messages):
    return "\n".join(str(m.get("content") or "") for m in messages)


class Router:
    """按名字答话的假模型;每次收到什么都记下来。"""

    providers: dict = {}

    def __init__(self, answer=lambda text: "做好了"):
        self.answer, self.seen = answer, []

    def classify_task(self, _messages):
        return "general"

    async def chat(self, messages, **kw):
        self.seen.append(messages)
        out = self.answer(text_of(messages))
        if asyncio.iscoroutine(out):
            out = await out
        return SimpleNamespace(
            content=out, tool_calls=None, input_tokens=1, output_tokens=1, provider="p", model="m", latency_ms=1
        )


@pytest.fixture
def team_with(monkeypatch):
    def _use(router):
        factory = AgentFactory(router)
        monkeypatch.setattr("core.agent_factory.get_agent_factory", lambda *_a, **_k: factory)
        monkeypatch.setattr(type(get_openclawd()), "_get_router", lambda _self: router)
        monkeypatch.setattr(type(get_openclawd()), "_collect_tools", lambda _self: list(team_tool.TEAM_TOOLS))
        return router

    return _use


# ── 话里明说的照样直达,只是提到这些词的不算 ───────────────────────────


@pytest.mark.parametrize(
    "said, mode",
    [
        ("组个特种小队把这事办了", "specialized"),
        ("派特种部队去查清楚", "specialized"),
        ("用 swarm 想几个名字", "swarm"),
        ("组个团队走流水线,先查再写", "pipeline"),
        ("派三个 agent 做审分离", "critic"),
    ],
)
def test_naming_a_way_of_working_gets_that_way(said, mode):
    assert wants_a_team(said) and select_collaboration_mode(said)["mode"] == mode


@pytest.mark.parametrize(
    "said",
    ["帮我给团队写封邮件", "写个递归函数", "并行计算是什么", "docker swarm 怎么配", "用我们团队的模板写周报"],
)
def test_only_mentioning_the_word_calls_nobody(said):
    assert not wants_a_team(said)


# ── 主智能体手里一直有这个工具 ────────────────────────────────────────


def test_the_main_agent_always_has_it_in_hand():
    names = {t["function"]["name"] for t in Toolbox(get_openclawd()._collect_tools()).tools}
    assert team_tool.TOOL in names, "不用先搜才找得到"


def test_it_is_told_what_each_way_is_for_and_when_not_to():
    about = team_tool.TEAM_TOOLS[0]["function"]["description"]
    assert all(mode in about for mode in TEAM_MODES)
    assert "怎么说都算" in about and "不用:" in about
    assert set(TEAM_MODES) == {s.value for s in TeamStrategy}


# ── 真叫一队 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_parts_and_the_brief_reach_everyone(team_with):
    router = team_with(Router())
    out = await get_openclawd()._dispatch_tool_call(
        team_tool.TOOL,
        {"goal": "接上 NATS", "mode": "specialized", "known": "机器在内网 10.0.0.5", "parts": PARTS},
    )
    assert out["success"], out
    assert len(out["result"]["members"]) == 2 and out["result"]["mode"] == "specialized"
    said = [text_of(m) for m in router.seen]
    assert not any("分解为" in x for x in said), "已经分好了,不再花一次调用去拆"
    working = [x for x in said if "你只做自己那一份" in x]
    assert len(working) == 2
    assert all("接上 NATS" in x and "10.0.0.5" in x and "只有你查到的" in x for x in working)
    assert any("只有一个人提到的也可能是关键" in x for x in said), "综合时不能只数人头"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "picked, done_as", [("swarm", "specialized"), ("parallel", "specialized"), ("critic", "critic")]
)
async def test_work_already_split_is_not_done_twice(team_with, picked, done_as):
    """真模型分好了几份却选了 swarm:分工此前被悄悄丢掉,几个人重复做同一件事。"""
    team_with(Router(lambda _t: '{"verdict": "pass", "feedback": ""}'))
    out = await team_tool.dispatch_team_tool("work", {"goal": "g", "mode": picked, "parts": PARTS})
    assert out["success"] and out["result"]["mode"] == done_as


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(TEAM_MODES))
async def test_everyone_hears_the_users_own_words(team_with, monkeypatch, tmp_path, mode):
    """主智能体转述时会漏掉要求,也会编几条;原话由代码带上。"""
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    carry_on.reset_unfinished()
    split = json.dumps(PARTS, ensure_ascii=False)
    router = team_with(Router(lambda x: split if "分解为" in x else '{"verdict": "pass", "feedback": ""}'))
    token = carry_on.begin("帮我接上 NATS,千万别动生产库", source="panel")
    try:
        await team_tool.dispatch_team_tool("work", {"goal": "接上 NATS", "mode": mode, "known": "预算 50 万"})
    finally:
        carry_on.end(token)
        carry_on.reset_unfinished()
    for heard in map(text_of, router.seen):
        assert "千万别动生产库" in heard and "以这里为准" in heard and "先核实" in heard


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


def pictures_in(messages):
    return [
        p["image_url"]["url"].rsplit(",", 1)[1]
        for m in messages
        if isinstance(m.get("content"), list)
        for p in m["content"]
        if p.get("type") == "image_url"
    ]


@pytest.fixture
def screen(monkeypatch):
    """电脑此刻的屏幕画面;返回开关:False 就是拿不到。"""
    from core.perception import desktop_perception_store as store

    now = store.DesktopPerceptionStore()
    monkeypatch.setattr(store, "get_desktop_perception_store", lambda: now)
    now.update_frame("U0NSRUVO", source="desktop_screen")
    now.update_frame("Q0FNRVJB", source="desktop_camera")
    return now


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(TEAM_MODES))
async def test_the_picture_the_user_sent_reaches_everyone(team_with, monkeypatch, tmp_path, screen, mode):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    carry_on.reset_unfinished()
    split = json.dumps(PARTS, ensure_ascii=False)
    router = team_with(Router(lambda x: split if "分解为" in x else '{"verdict": "pass", "feedback": ""}'))
    sent = MultiModalContext(images=[MultiModalImage(mime="image/png", data=PNG)])
    token = carry_on.begin("照这张图做", source="panel", seen=sent)
    try:
        await team_tool.dispatch_team_tool("work", {"goal": "g", "mode": mode})
        carry_on.get_unfinished().saved()
        kept = open(carry_on.get_unfinished()._path, encoding="utf-8").read()
        assert "照这张图做" in kept and PNG not in kept, "图只放内存,不写盘"
    finally:
        carry_on.end(token)
    assert carry_on.seen_now() is None, "事情做完图就不留了"
    carry_on.reset_unfinished()
    assert router.seen and all(pictures_in(m) == [PNG] for m in router.seen), "屏幕没要就不发"


@pytest.mark.asyncio
async def test_the_screen_goes_along_only_when_asked_for(team_with, screen):
    router = team_with(Router())
    work = {"goal": "看看屏幕上这个报错", "mode": "swarm", "screen": True}
    assert (await team_tool.dispatch_team_tool("work", work))["success"]
    assert router.seen and all(pictures_in(m) == ["U0NSRUVO"] for m in router.seen), "只带屏幕,不带摄像头"

    screen.pause()
    out = await team_tool.dispatch_team_tool("work", work)
    assert not out["success"] and "拿不到" in out["error"], "暂停了就不发,也不装作看过"


def test_the_screen_is_never_crowded_out_by_what_was_sent(screen):
    many = MultiModalContext(images=[MultiModalImage(mime="image/png", data=PNG)] * 6)
    shown = build_user_message_content("x", team_tool.with_the_screen(many))
    assert len(shown) == 5 and shown[-1]["image_url"]["url"].endswith("U0NSRUVO")


def test_a_briefing_says_only_what_there_is():
    assert team_tool.briefing("做这个") == "做这个"
    assert team_tool.briefing("做这个", "", "做这个") == "做这个", "原话就是目标时不重复"
    assert carry_on.words_now() == "", "不在一件事里就没有原话"


@pytest.mark.asyncio
async def test_without_parts_the_team_splits_it_itself(team_with):
    router = team_with(Router(lambda x: json.dumps(PARTS, ensure_ascii=False) if "分解为" in x else "做好了"))
    out = await team_tool.dispatch_team_tool("work", {"goal": "接上 NATS", "mode": "specialized"})
    assert out["success"] and len(out["result"]["members"]) == 2
    assert any("分解为" in text_of(m) for m in router.seen)


@pytest.mark.asyncio
async def test_someone_in_a_team_cannot_call_another(team_with):
    inner = {}

    async def answer(text):
        if "你只做自己那一份" in text and not inner:
            inner.update(await team_tool.dispatch_team_tool("work", {"goal": "再叫一队", "mode": "swarm"}))
        return "做好了"

    team_with(Router(answer))
    out = await team_tool.dispatch_team_tool("work", {"goal": "g", "mode": "specialized", "parts": PARTS})
    assert out["success"] and not inner["success"] and "已经在一个队里" in inner["error"]
    assert not team_tool.in_a_team(), "队散了就又能叫了"


def test_members_do_not_even_see_the_tool(team_with):
    team_with(Router())
    given = {}
    team = SimpleNamespace(
        strategy=TeamStrategy.SPECIALIZED, set_tools=lambda tools, dispatch_fn: given.update(tools=tools)
    )
    team_tool.give_tools(team, "s")
    assert team_tool.TOOL not in {t["function"]["name"] for t in given["tools"]}


@pytest.mark.asyncio
async def test_a_team_that_got_nothing_done_says_so(team_with):
    def boom(_text):
        raise RuntimeError("连不上模型")

    team_with(Router(boom))
    out = await team_tool.dispatch_team_tool("work", {"goal": "g", "mode": "parallel"})
    assert out["success"] is False and out["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"goal": "", "mode": "swarm"}, {"goal": "g", "mode": "军团"}])
async def test_a_wrong_call_is_told_what_is_wrong(args):
    out = await team_tool.dispatch_team_tool("work", args)
    assert not out["success"] and out["error"]


@pytest.mark.asyncio
async def test_a_team_may_take_longer_than_one_ordinary_tool_call(team_with):
    async def slow(_text):
        await asyncio.sleep(0.15)
        return "做好了"

    team_with(Router(slow))
    call = team_tool.dispatch_team_tool("work", {"goal": "g", "mode": "specialized", "parts": PARTS})
    assert (await run_within(call, 0.1))["success"]


@pytest.mark.asyncio
async def test_but_a_team_has_its_own_limit(team_with, monkeypatch):
    monkeypatch.setattr(team_tool, "TEAM_LIMIT_S", 0.05)

    async def forever(_text):
        await asyncio.sleep(30)

    team_with(Router(forever))
    out = await get_openclawd()._dispatch_tool_call(team_tool.TOOL, {"goal": "g", "mode": "swarm"})
    assert out["success"] is False and "叫停" in out["error"], "超时也要说得出原因"
    assert not team_tool.in_a_team()


@pytest.mark.parametrize("parts", [None, [], PARTS[:1], [{"title": "x"}, {"description": "y"}], "乱写"])
def test_a_split_that_is_not_a_split_is_ignored(parts):
    assert team_tool.usable_parts(parts) == []
