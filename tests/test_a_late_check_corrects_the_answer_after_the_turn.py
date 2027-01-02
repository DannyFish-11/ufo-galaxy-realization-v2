"""一轮结束之后,慢的一级在后台核:对着这一轮查到的原文、再不行联网搜到的;对不上的给那条回答挂晚到的勘误。

docs/GROUNDED_AGENT_DESIGN.md §3.3「这一轮已经结束」、§8「不设裁判」。核心约束:

* 不找别的模型裁决,只有一家云端也核得了;没配云端(或只用本地模型)就不核,并且照实说;
* 说「冲突」却指不出是哪一条原文、改出来的数原文里没有 → 当没核(查不到不等于说错了);
* 这一轮查到过的不再出门搜;说他自己的事的句子不发到外面去搜;
* 后台任务不在这一轮的上下文里跑(核的字不流进人的对话);
* 勘误落三处:会话里的文字、面板的 WS ``revise`` 帧、岛上一张卡。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from types import SimpleNamespace

import pytest

from core import grounds, live_check
from core import live_check_late as late
from core.live_check import REFUTED, SUPPORTED, Revision


def test_what_gets_checked_after_the_turn():
    assert late.late_kinds("我猜明天上海会下雨。") == ("conjecture",)
    assert late.late_kinds("它大概是 2019 年发布的。") == ("conjecture",)
    assert late.late_kinds("你可能需要先重启一下。") == (), "给人的建议不是对事实的猜"
    assert late.late_kinds("目前最新的版本是 3.13。") == ("current_fact",)
    assert late.late_kinds("目前一切正常。") == (), "没有数字的「目前」不值得联网核"
    assert late.late_kinds("你说的是哪一个？") == ()


def test_at_most_two_sentences_and_guesses_first():
    text = "目前最新版本是 3.13。今年发布了 5 个版本。我猜下个月还会发布。现在价格是 99 元。"
    picked = late.candidates(text)
    assert len(picked) == late.MAX_LATE_CHECKS == 2
    assert picked[0][2] == "conjecture"


def test_sentences_the_fast_tier_already_checked_are_skipped():
    text = "目前最新版本是 3.13。"
    assert late.candidates(text, already=["目前最新版本是 3.13。"]) == []


def _say(relation, fix="", basis="3.14"):
    return json.dumps({"basis": basis, "relation": relation, "fix": fix}, ensure_ascii=False)


@pytest.mark.parametrize(
    "reply, want",
    [
        (_say("冲突", "最新版本是 3.14"), ("最新版本是 3.14", "web:a")),
        (_say("支持"), ("", "web:a")),
        (_say("冲突", "最新版本是 3.99"), None),  # 原文里没有 3.99
        (_say("冲突"), None),
        (_say("冲突", "最新版本是 3.14", basis="3.14 已经停用"), None),  # 原文里没有这一截
        (_say("没提到"), None),
        ("不是 JSON", None),
    ],
)
def test_a_correction_needs_a_source_the_code_can_find(reply, want):
    async def ask(_system, _content):
        return reply

    point, where = asyncio.run(grounds.against(ask, "最新版本是 3.13", [("web:a", "3.14 is out")]))
    assert ((point.fix, where) if where else None) == want
    assert bool(point.basis) is bool(where)


class _FakeRouter:
    def __init__(self, reply="", cloud=True):
        from core.multi_llm_router import ProviderConfig

        name, url = ("deepseek", "https://api.example.com") if cloud else ("ollama", "http://localhost:11434")
        self.providers = {
            name: ProviderConfig(
                name=name,
                base_url=url,
                api_key="k",
                models=["m"],
                default_model="m",
                source_type="cloud" if cloud else "local",
            )
        }
        self.asked = []
        self.reply = reply

    async def chat(self, messages, provider=None, **kw):
        self.asked.append(messages[-1]["content"])
        return SimpleNamespace(content=self.reply)


@pytest.fixture
def web(monkeypatch):
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)  # 不用任何钥匙
    queries = []

    async def fake_search(query):
        queries.append(query)
        return [{"title": "Python 3.14 released", "url": "https://py.example/314", "description": "3.14 is out"}]

    monkeypatch.setattr(late, "_search", fake_search)
    return queries


def test_one_cloud_and_no_search_key_is_enough(monkeypatch, web):
    router = _FakeRouter(_say("冲突", "最新版本是 3.14"))
    monkeypatch.setattr(late, "_router", lambda: router)
    revs = asyncio.run(late.check_turn("目前最新的版本是 3.13。"))
    assert [(r.verdict, r.note, r.source) for r in revs] == [(REFUTED, "最新版本是 3.14", "web:https://py.example/314")]


def test_what_was_found_this_turn_is_looked_at_before_going_out(monkeypatch, web):
    router = _FakeRouter(_say("冲突", "最新版本是 3.14"))
    monkeypatch.setattr(late, "_router", lambda: router)
    revs = asyncio.run(late.check_turn("目前最新的版本是 3.13。", found=[("shell__run", "Python 3.14")]))
    assert web == [] and revs[0].source == "turn:shell__run"


def test_his_own_affairs_are_never_sent_to_a_search_engine(monkeypatch, web):
    router = _FakeRouter(_say("没提到"))
    monkeypatch.setattr(late, "_router", lambda: router)
    for said in ("我猜你的合同今年 3 月到期。", "目前家里有 3 盏灯开着。", "我猜文件在 D:\\资料 里。"):
        assert not late.may_search(said)
        asyncio.run(late.check_turn(said, found=[("x", "y")]))
    assert web == [] and late.may_search("我猜它是 2019 年发布的。")


def test_without_a_cloud_model_nothing_changes_and_it_says_why(monkeypatch, web):
    router = _FakeRouter(cloud=False)
    monkeypatch.setattr(late, "_router", lambda: router)
    assert asyncio.run(late.check_turn("目前最新的版本是 3.13。")) == []
    able, why = late.ready()
    assert not able and "云端" in why and router.asked == [] and web == []
    router = _FakeRouter()
    monkeypatch.setenv("GALAXY_LOCAL_ONLY", "1")
    assert late.ready()[0] is False


def test_a_confirmed_guess_comes_back_as_supported(monkeypatch, web):
    monkeypatch.setattr(late, "_router", lambda: _FakeRouter(_say("支持")))
    revs = asyncio.run(late.check_turn("我猜 3.14 已经发布了。"))
    assert [r.verdict for r in revs] == [SUPPORTED]
    assert "已核实" in live_check.corrected_text("我猜 3.14 已经发布了。", revs)


def test_a_supported_plain_fact_is_left_alone(monkeypatch, web):
    monkeypatch.setattr(late, "_router", lambda: _FakeRouter(_say("支持")))
    assert asyncio.run(late.check_turn("目前最新的版本是 3.14。")) == []


def test_the_correction_lands_in_the_session_the_panel_and_the_island(monkeypatch):
    from core import island_cards
    from core.session_manager import get_session_manager

    sm = get_session_manager()
    frames, cards = [], []

    class _Bridge:
        async def _ws_broadcast(self, frame):
            frames.append(frame)

    import core.lumiv_websocket_bridge as bridge

    monkeypatch.setattr(bridge.GalaxyPresenceBridge, "get_instance", classmethod(lambda cls: _Bridge()))
    monkeypatch.setattr(island_cards, "post_card", lambda cid, **f: cards.append((cid, f)))
    rev = Revision(0, "目前最新的版本是 3.13。", REFUTED, "最新版本是 3.14", "web:https://py.example/314")

    async def go():
        sid = f"late-test-{time.time_ns()}"
        await sm.ensure_session(sid, user_id="u")
        await sm.add_message(sid, "assistant", "目前最新的版本是 3.13。还要别的吗？")
        await late.deliver(sid, [rev])
        return sid, sm.get_full_history(sid)[-1]

    sid, msg = asyncio.run(go())
    assert msg["content"].startswith("目前最新的版本是 3.13。（更正：最新版本是 3.14）")
    assert msg["metadata"]["revisions"][-1]["late"] is True
    assert frames and frames[0]["type"] == "revise" and frames[0]["payload"]["session_id"] == sid
    assert frames[0]["payload"]["revisions"][0]["verdict"] == REFUTED
    assert cards and cards[0][0] == f"late-revise:{sid}" and "更正" in cards[0][1]["title"]


def test_background_sources_are_not_checked():
    assert late.after_turn("目前最新的版本是 3.13。", session_id="s", source="ambient") is False
    assert late.after_turn("你好呀。", session_id="s", source="chat") is False


def test_the_background_check_does_not_run_inside_the_turn(monkeypatch):
    """核在一个空上下文里跑:这一轮的账、这一轮的令牌流,它都看不见。"""
    seen = {}

    async def fake_run(text, sid, found, already):
        seen["turn"] = live_check._TURN.get()

    monkeypatch.setattr(late, "_run", fake_run)

    async def go():
        with live_check.use_turn(live_check.TurnLedger()):
            assert late.after_turn("目前最新的版本是 3.13。", session_id="s", source="chat")
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert seen == {"turn": None}


def test_the_presence_runtime_hands_the_turn_over_before_closing_it():
    from core import desktop_presence_runtime as rt

    src = inspect.getsource(rt)
    assert src.index("_live_check.late_check(") < src.index("_live_check.close_turn(_turn_token)")


def test_late_check_skips_what_the_fast_tier_already_said(monkeypatch):
    got = {}
    monkeypatch.setattr(late, "after_turn", lambda text, **kw: got.update(text=text, **kw) or True)
    ledger = live_check.TurnLedger()
    ledger.note("web__search", True, "", {"query": "python"}, "3.14 is out")
    ledger.note("lights", True)
    ledger._revisions[0] = Revision(0, "已经打开了。", REFUTED, "没做成", "turn_ledger")
    with live_check.use_turn(ledger):
        assert live_check.late_check({"response": "已经打开了。目前最新版本是 3.13。"}, session_id="s", source="chat")
    assert got["already"] == ["已经打开了。"] and got["found"] == [("web__search", "3.14 is out")]


def test_the_status_says_what_is_missing(monkeypatch):
    monkeypatch.setattr(late, "_router", lambda: _FakeRouter(cloud=False))
    st = late.status()
    assert st["late"]["available"] is False and "云端" in st["late"]["detail"]
    assert st["conjectures"]["hit_rate"] is None or isinstance(st["conjectures"]["hit_rate"], float)
