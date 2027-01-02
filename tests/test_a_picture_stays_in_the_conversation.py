"""用户发来的图留在它原来的那句话上,后面几句还看得见;叫来的队员也看得见。

以前历史只留文字:先发图、下一句再说「找几个人看看刚才那张」,谁都看不到图。
"""

from __future__ import annotations

import base64
import io
import json

import pytest
from PIL import Image

from core.agent.multimodal_messages import EARLIER_SOURCE, build_user_message_content
from core.agent.task_context import earlier_turns
from core.agent.turn import UNANSWERED, build_turn
from core.context_compaction import compact_messages, estimate_tokens
from core.routing_tail import seeing_first
from core.schemas.multimodal import MultiModalContext, MultiModalImage
from core.session_manager import SessionManager
from core.session_memory_facade import (
    build_unified_context_uncached,
    record_session_turn,
    sent_pictures,
    with_earlier_pictures,
)

SID = "talk"


def picture(name: str, source: str = "upload") -> MultiModalImage:
    return MultiModalImage(mime="image/png", data=base64.b64encode(name.encode()).decode(), source=source)


def ctx(*names: str, source: str = "upload") -> MultiModalContext:
    return MultiModalContext(images=[picture(n, source) for n in names])


def seen_in(content) -> list:
    """这条消息里的图,按名字。"""
    parts = content if isinstance(content, list) else []
    return [
        base64.b64decode(p["image_url"]["url"].split(",", 1)[1]).decode() for p in parts if p["type"] == "image_url"
    ]


@pytest.fixture
def sm(monkeypatch, tmp_path):
    import core.session_manager as module

    monkeypatch.setenv("GALAXY_NATIVE_MM_CHAT", "1")
    monkeypatch.setattr(module, "_SESSION_FILE", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(module, "_EVIDENCE_DIR", str(tmp_path))
    one = SessionManager()
    one._sessions.clear()
    monkeypatch.setattr("core.session_memory_facade.get_session_manager", lambda: one)
    return one


async def said(sm, text: str, mm=None, reply: str = "好"):
    await record_session_turn(conversation_session_id=SID, role="user", content=text, pictures=sent_pictures(mm))
    if reply:
        await record_session_turn(conversation_session_id=SID, role="assistant", content=reply)


def next_turn(text: str = "它左上角写的什么") -> list:
    return build_turn(text, build_unified_context_uncached(SID, text))


async def test_a_later_turn_still_shows_the_picture_where_it_was_sent(sm):
    await said(sm, "看这张", ctx("猫"))
    await said(sm, "谢谢")
    messages = next_turn()
    assert [(m["role"], seen_in(m["content"])) for m in messages[1:]] == [
        ("user", ["猫"]),
        ("assistant", []),
        ("user", []),
        ("assistant", []),
        ("user", []),
    ]
    assert "已经不在了" not in messages[-1]["content"], "图都在就别说看不到"
    assert messages == next_turn() or messages[:-1] == next_turn()[:-1], "前面每轮逐字一样,前缀缓存才命中"


async def test_a_turn_that_got_no_answer_is_still_there_and_marked(sm):
    """那一轮超时了:图和话还在,它的位置写明没回成 —— 两句用户的话连着放,有的本地模型不收。"""
    await said(sm, "看这张", ctx("猫"), reply="")
    await record_session_turn(conversation_session_id=SID, role="user", content="", pictures=sent_pictures(ctx("狗")))
    messages = next_turn()
    assert [(m["role"], seen_in(m["content"])) for m in messages[1:]] == [
        ("user", ["猫"]),
        ("assistant", []),
        ("user", ["狗"]),
        ("assistant", []),
        ("user", []),
    ]
    assert messages[2]["content"] == messages[4]["content"] == UNANSWERED


async def test_the_plan_carries_the_history_with_its_pictures(sm, monkeypatch):
    """真面板连真后端跑出来的:执行计划规定上下文只能是文字,历史里一带图,后面每一句都报错。"""
    from core.agent.execution_planner import ExecutionPlan, ExecutionPlanner
    from core.agent.intent_router import IntentResult
    from core.agent.turn import CONVERSATION_KEY

    got = {}

    class Factory:
        def create_from_template(self, *_a, **_kw):
            config = type("C", (), {"name": "x"})
            return type("A", (), {"id": "a", "config": config, "speaks": False})()

        async def execute_agent_task(self, _id, task):
            got.update(task)
            return {"success": True, "results": []}

    monkeypatch.setattr("core.agent_factory.get_agent_factory", lambda *_a: Factory())
    await said(sm, "看这张", ctx("猫"))
    plan = ExecutionPlan(
        message="它是什么颜色",
        intent=IntentResult(mode="chat", confidence=1.0),
        context=build_unified_context_uncached(SID, "它是什么颜色"),
    )
    await ExecutionPlanner()._run_single_agent(plan, [], [])
    assert seen_in(got[CONVERSATION_KEY][1]["content"]) == ["猫"]


async def test_only_what_the_user_sent_is_kept_never_the_screen_of_that_moment(sm):
    mm = MultiModalContext(images=[picture("屏幕", "desktop_screen"), picture("脸", "desktop_camera"), picture("猫")])
    await said(sm, "看这张", mm)
    assert seen_in(next_turn()[1]["content"]) == ["猫"]


async def test_pictures_are_never_written_to_disk_and_after_a_restart_it_says_so(sm):
    await said(sm, "看这张", ctx("猫"))
    kept = json.dumps(sm.get_session(SID).to_dict(), ensure_ascii=False)
    assert "看这张" in kept and picture("猫").data not in kept

    from core.session_manager import Session

    sm._sessions[SID] = Session.from_dict(json.loads(kept))
    messages = next_turn()
    first, asked = messages[1]["content"], messages[-1]["content"]
    assert isinstance(first, str) and "1 张已经不在了" in first, "看不到要照实说,不能让它装作看得到"
    assert "已经不在了,你现在看不到:「看这张」。" in asked, "只写在前面那句话上,真模型照样编;要在这次问的旁边再说一遍"


async def test_only_the_last_few_pictures_are_kept(sm):
    await said(sm, "一", ctx("a", "b", "c"))
    await said(sm, "二", ctx("d", "e"))
    messages = next_turn()
    assert seen_in(messages[1]["content"]) == ["b", "c"] and "1 张已经不在了" in messages[1]["content"][0]["text"]
    assert seen_in(messages[3]["content"]) == ["d", "e"]
    assert "看不到:「一」(其中 1 张)。" in messages[-1]["content"], "说清是哪句的、少了几张"


async def test_clearing_the_conversation_forgets_its_pictures(sm):
    await said(sm, "看这张", ctx("猫"))
    sm.clear_history(SID)
    assert with_earlier_pictures(SID, None) is None


async def test_a_branch_of_the_conversation_keeps_them(sm):
    await said(sm, "看这张", ctx("猫"))
    child = await sm.fork_session(SID)
    assert [p.data for p in child.history[0].pictures] == [picture("猫").data]


async def test_junk_in_the_metadata_does_not_lose_the_history(sm):
    await record_session_turn(conversation_session_id=SID, role="user", content="离线说的", metadata={"pictures": "x"})
    assert next_turn()[1]["content"] == "离线说的"


# ── 交给别人做 ─────────────────────────────────────────────────────────


async def test_others_get_earlier_pictures_first_and_told_apart(sm):
    await said(sm, "这是旧版", ctx("旧"))
    content = build_user_message_content("比一比", with_earlier_pictures(SID, ctx("新")))
    assert [p.get("text") or seen_in([p])[0] for p in content] == [
        "比一比",
        "图 A(之前几句里发的):",
        "旧",
        "图 B(这一次的):",
        "新",
    ]
    assert "用户:这是旧版 [附图 1 张]" in earlier_turns(SID)


async def test_what_was_just_sent_comes_before_what_was_sent_earlier(sm):
    await said(sm, "一", ctx("a", "b", "c", "d"))
    images = with_earlier_pictures(SID, ctx("e", "f"), room=3).images
    assert [(base64.b64decode(i.data).decode(), i.source) for i in images] == [
        ("d", EARLIER_SOURCE),
        ("e", "upload"),
        ("f", "upload"),
    ]
    assert len(with_earlier_pictures(SID, ctx("1", "2", "3", "4")).images) == 4


async def test_the_same_picture_is_not_handed_over_twice(sm):
    await said(sm, "看这张", ctx("猫"))
    again = ctx("猫")
    assert with_earlier_pictures(SID, again) is again


async def test_the_team_sees_a_picture_from_an_earlier_turn(sm, monkeypatch):
    from core import team_tool

    got = {}

    class Team:
        strategy = type("S", (), {"value": "critic"})
        team_id, parts = "t", []

        def set_tools(self, *_a, **_kw):
            pass

        async def execute(self, brief, context, multimodal_context=None):
            got["mm"] = multimodal_context
            return type("R", (), {"member_results": [], "synthesized": "ok", "messages": [], "success": True})()

    class Manager:
        def __init__(self, **_kw):
            pass

        async def create_team(self, **_kw):
            return Team()

        def disband_team(self, _id):
            pass

    monkeypatch.setattr("core.agent_team.TeamManager", Manager)
    monkeypatch.setattr("core.agent_factory.get_agent_factory", lambda *_a: None)
    monkeypatch.setattr(
        "core.openclawd.get_openclawd",
        lambda: type(
            "C", (), {"_get_router": lambda self: None, "_collect_tools": lambda self: [], "_dispatch_tool_call": None}
        )(),
    )
    await said(sm, "看这张", ctx("猫"))
    out = await team_tool.dispatch_team_tool("work", {"goal": "看看刚才那张", "mode": "critic"}, session_id=SID)
    assert out["success"] and [i.data for i in got["mm"].images] == [picture("猫").data]


# ── 选谁来答、算多长 ───────────────────────────────────────────────────


class _Router:
    def __init__(self, **local):
        from types import SimpleNamespace as NS

        self.providers = {
            "textonly": NS(supports_audio=True, source_type=local.get("first", "cloud")),
            "eyes": NS(supports_vision=True, source_type="cloud"),
            "mine": NS(source_type="user"),
        }


ORDER = ["textonly:t", "mine:m", "eyes:e"]
WITH_PICTURE = [{"role": "user", "content": build_user_message_content("看", ctx("猫"))}]


def test_a_model_known_to_be_blind_goes_last_when_there_is_a_picture(monkeypatch):
    assert seeing_first(_Router(), ORDER, WITH_PICTURE) == ["mine:m", "eyes:e", "textonly:t"]
    assert seeing_first(_Router(), ORDER, [{"role": "user", "content": "没图"}]) == ORDER


def test_a_picture_never_moves_someone_off_their_local_model(monkeypatch):
    monkeypatch.setattr("core.multi_llm_router.is_local_provider", lambda name, _cfg=None: name == "textonly")
    assert seeing_first(_Router(), ORDER, WITH_PICTURE) == ORDER


def test_a_picture_counts_as_a_picture_not_as_its_encoding():
    big = base64.b64encode(bytes(300_000)).decode()
    message = {
        "role": "user",
        "content": build_user_message_content(
            "看", MultiModalContext(images=[MultiModalImage(mime="image/png", data=big)])
        ),
    }
    assert 1000 < estimate_tokens([message]) < 3000, "按编码算是十几万,一张截图就把整段历史压掉了"


def test_archiving_old_turns_does_not_write_the_picture_to_disk(monkeypatch):
    archived = {}
    monkeypatch.setattr("core.context_archive.archive_segment", lambda _s, m, _t: archived.update(m=m) or 1)
    messages = [*WITH_PICTURE, *[{"role": "user", "content": str(i)} for i in range(40)]]
    assert compact_messages(messages, lambda _t: "摘要", session_id=SID)
    assert archived["m"][0]["content"] == "看\n[这里有 1 张图,没有归档]"


def test_a_big_picture_is_shrunk_before_it_is_kept():
    out = io.BytesIO()
    Image.effect_noise((2400, 1200), 80).save(out, "PNG")
    big = MultiModalImage(mime="image/png", data=base64.b64encode(out.getvalue()).decode())
    kept = sent_pictures(MultiModalContext(images=[big]))[0]
    assert max(Image.open(io.BytesIO(base64.b64decode(kept.data))).size) == 1568 and kept.mime == "image/jpeg"


def test_nothing_sent_is_nothing_kept():
    assert sent_pictures(None) == [] and sent_pictures({"images": []}) == []
