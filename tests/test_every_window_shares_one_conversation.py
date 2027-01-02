"""电脑、手机、手表是同一个智能体的几扇窗口：说的话进同一条对话主线，接的是同一份上下文。

原来（2026-10-08）各设备各有各的对话：手机上说过的，电脑上不知道。所有者 2026-12 改了主意：
跨设备打开以后，手机上的对话就等于和中心智能体的对话，共用一份上下文。这里钉住新的规则：

* 设备上说的话进主线，电脑、手机、手表谁先开口都一样；
* 设备自己编的会话号不另起一条；人点名要接的那条真实对话照它；
* 机器通道的旁支（自发工作、心跳、看屏幕、通话里交办的事）不会被选成主线；
* 以前按设备分开记的会话，恢复时并进同一套记忆；
* 共用的只有上下文 —— 表达仍各归各的（``core/presence_line.py``，另有测试钉住）。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from core import presence_line
from core.conversation_mainline import (
    DEFAULT_MAINLINE_OWNER,
    conversation_owner,
    mainline_session_id,
    session_is_a_conversation,
    window_conversation_id,
)
from core.session_identity import build_canonical_session_identity


@pytest.fixture()
def sm(tmp_path, monkeypatch):
    import core.session_manager as smmod

    monkeypatch.setattr(smmod, "_SESSION_FILE", str(tmp_path / "sessions.json"))
    mgr = smmod.SessionManager()
    monkeypatch.setattr(smmod, "_session_manager", mgr)
    monkeypatch.setenv("GALAXY_DEVICE_ID", "desk-host")
    monkeypatch.setattr(presence_line, "_registered_local_ids", set())
    return mgr


def _say(sm, sid, text, device_id=""):
    asyncio.run(sm.add_message(sid, "user", text, device_id=device_id))
    time.sleep(0.005)  # updated_at 要能分出先后


def _desktop_chat(sm, text="帮我整理桌面"):
    s = asyncio.run(sm.create_session(DEFAULT_MAINLINE_OWNER, ""))  # 面板发起：不带设备号
    _say(sm, s.id, text)
    return s


def _texts(sm, sid):
    return [t["content"] for t in sm.get_full_history(sid)]


def test_what_is_said_on_the_phone_and_the_watch_joins_the_desktop_conversation(sm):
    desk = _desktop_chat(sm)
    for device, text in (("phone-1", "明天几点的闹钟"), ("watch-1", "改成八点")):
        ident = build_canonical_session_identity(session_id=window_conversation_id(), device_id=device)
        assert ident.conversation_session_id == desk.id, device
        _say(sm, ident.conversation_session_id, text, device)
    assert _texts(sm, mainline_session_id()) == ["帮我整理桌面", "明天几点的闹钟", "改成八点"]
    assert {"phone-1", "watch-1"} <= set(sm.get_session(desk.id).devices), "谁说的仍记得住"


def test_a_device_that_names_no_conversation_lands_in_the_mainline_too(sm):
    desk = _desktop_chat(sm)
    assert build_canonical_session_identity(device_id="watch-1").conversation_session_id == desk.id


def test_the_phone_may_speak_first_and_the_desktop_picks_it_up(sm):
    sid = window_conversation_id()
    assert sid, "还没有任何对话时，手机开口就开出主线"
    build_canonical_session_identity(session_id=sid, device_id="phone-1")
    _say(sm, sid, "帮我订明早七点的车", "phone-1")
    assert mainline_session_id() == sid
    assert build_canonical_session_identity().conversation_session_id == sid, "电脑接着的是同一条"


def test_when_the_desktop_opens_a_new_conversation_the_other_windows_follow(sm):
    first = _desktop_chat(sm)
    assert window_conversation_id() == first.id
    second = _desktop_chat(sm, "换个话题")
    assert window_conversation_id() == second.id


def test_a_number_the_device_made_up_does_not_start_another_conversation(sm):
    desk = _desktop_chat(sm)
    assert window_conversation_id("phone_local_9f2") == desk.id
    assert sm.get_session("phone_local_9f2") is None


def test_a_conversation_the_person_picked_on_the_device_is_kept(sm):
    older = _desktop_chat(sm, "上周的行程")
    _desktop_chat(sm, "今天的事")
    assert window_conversation_id(older.id) == older.id


def test_a_reconciled_local_session_resolves_into_the_mainline(sm):
    desk = _desktop_chat(sm)
    assert sm.register_session_alias("phone_local_7", desk.id)
    assert window_conversation_id("phone_local_7") == desk.id


@pytest.mark.parametrize(
    "side",
    [
        "ambient-delegate-1",
        "control_1",
        "worker_1",
        "heartbeat_3",
        "active_perception",
        "vision_sampler_phone-1",
        "android_vision_phone-1",
        "voice_duplex:desktop",
        "device_call:watch-1",
    ],
)
def test_the_agents_own_side_threads_never_become_the_mainline(sm, side):
    desk = _desktop_chat(sm)
    asyncio.run(sm.ensure_session(side, user_id=DEFAULT_MAINLINE_OWNER))
    _say(sm, side, "旁支里的话")
    assert mainline_session_id() == desk.id


def test_a_session_an_older_version_left_behind_for_a_device_is_not_the_mainline(sm):
    desk = _desktop_chat(sm)
    old = asyncio.run(sm.create_session("device::phone-1", "phone-1"))
    _say(sm, old.id, "旧版本里手机自己的对话", "phone-1")
    assert not session_is_a_conversation(old.id, old)
    assert window_conversation_id(old.id) == desk.id


def test_every_window_belongs_to_the_same_person(sm):
    assert conversation_owner("") == conversation_owner("default") == DEFAULT_MAINLINE_OWNER
    assert conversation_owner("alice") == "alice", "明说了是别的用户就是别的用户"
    a = build_canonical_session_identity(user_id="alice").conversation_session_id
    assert a != _desktop_chat(sm).id
    assert build_canonical_session_identity(user_id="alice").conversation_session_id == a


def test_what_devices_said_before_the_change_is_adopted_into_the_same_memory(sm, monkeypatch):
    """老版本落盘的 ``device::<设备号>`` 会话：内容不动，改挂到同一个人、同一套记忆下。"""
    import core.session_manager as smmod

    desk = _desktop_chat(sm)
    old = asyncio.run(sm.create_session("device::phone-1", "phone-1"))
    _say(sm, old.id, "我家的猫叫团子", "phone-1")
    assert old.root_id != desk.root_id
    sm._persist_state()

    restored = smmod.SessionManager()
    adopted = restored.get_session(old.id)
    assert adopted.user_id == DEFAULT_MAINLINE_OWNER and adopted.root_id == desk.root_id
    assert [m.content for m in adopted.history] == ["我家的猫叫团子"]
    assert {s.id for s in restored.sessions_in_thread(desk.root_id)} == {desk.id, old.id}
    restored._persist_state()
    with open(smmod._SESSION_FILE, encoding="utf-8") as f:
        assert not [k for k in json.load(f)["user_active_session"] if k == "device::phone-1"]


def test_what_it_says_by_itself_lands_where_the_panel_reads(sm):
    from core.speaking_up import tell_person

    desk = _desktop_chat(sm)
    asyncio.run(tell_person("会议还有十分钟", source="ambient", aloud=False))
    assert sm.get_primary_session_id() == mainline_session_id() == desk.id
    assert "会议还有十分钟" in _texts(sm, desk.id)


def test_when_only_a_side_thread_exists_the_phone_opens_a_real_conversation(sm):
    """主人名下最近那条是旁支(设备自己另起的、自发工作的)时,不能接着用它 —— 那里的话哪扇窗口都看不见。"""
    for sid, device in (("phone-made-this-up", "phone-1"), ("ambient-1", "")):
        asyncio.run(sm.ensure_session(sid, user_id=DEFAULT_MAINLINE_OWNER, device_id=device))
        assert mainline_session_id() == ""
    opened = window_conversation_id()
    assert opened not in ("phone-made-this-up", "ambient-1")
    _say(sm, opened, "帮我订车", "phone-1")
    assert mainline_session_id() == opened and window_conversation_id() == opened


def test_a_phones_offline_talk_is_adopted_into_a_conversation_every_window_sees(sm):
    from core.routes.sessions import reconcile_session_to_canonical

    asyncio.run(sm.ensure_session("local-9", user_id="session::local-9", device_id="phone-1"))
    _say(sm, "local-9", "离线时说的", "phone-1")
    asyncio.run(reconcile_session_to_canonical(local_session_id="local-9", device_id="phone-1", session_manager=sm))
    assert "离线时说的" in _texts(sm, mainline_session_id())


@pytest.mark.parametrize("source, whose", [("ambient", "system"), ("desktop", "user")])
def test_what_it_decided_to_do_by_itself_is_not_written_down_as_the_persons_words(sm, monkeypatch, source, whose):
    from types import SimpleNamespace

    from core import liminal_activity
    from core.focus_stack import get_focus_stack
    from core.session_memory_facade import record_session_turn

    desk = _desktop_chat(sm)
    monkeypatch.setattr(liminal_activity, "current_runtime_session", lambda: SimpleNamespace(source=source))
    asyncio.run(record_session_turn(conversation_session_id=desk.id, role="user", content="查一下编译报错"))
    last = sm.get_full_history(desk.id)[-1]
    assert last["role"] == whose and "查一下编译报错" in last["content"]
    assert ("查一下编译报错" in str(get_focus_stack(desk.id).current)) is (whose == "user")
