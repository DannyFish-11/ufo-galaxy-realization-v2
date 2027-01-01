"""做到一半断了,回来接着做:真的走 handle_request 和调工具那条路,只有大脑是假的。"""

import asyncio
import json
import time

import pytest

from core import carry_on, desktop_presence_runtime, speaking_up


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(carry_on, "WAIT_FOR_PERSON_S", 0.0)
    carry_on.reset_unfinished()
    yield tmp_path / "unfinished.json"
    carry_on.reset_unfinished()


@pytest.fixture
def told(monkeypatch):
    out = []

    async def tell(text, *, source, device_id="", recorded=False, aloud=True):
        out.append((text, device_id))

    monkeypatch.setattr(speaking_up, "tell_person", tell)
    return out


@pytest.fixture
def asked(monkeypatch):
    """接着做的时候,交到正门的是什么。"""
    out = []

    class Runtime:
        async def handle_request(self, **kw):
            out.append(kw)
            return {"success": True, "response": "接着做完了"}

    monkeypatch.setattr(desktop_presence_runtime, "get_desktop_presence_runtime", lambda: Runtime())
    return out


def on_disk(path):
    carry_on.get_unfinished().saved()
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def the_backend_dies():
    """没有收尾,进程就没了:盘上留着什么,下一个就只看得到什么。"""
    carry_on.get_unfinished().saved()
    carry_on._current.set(None)
    carry_on.reset_unfinished()


async def pick_up_and_finish():
    n = carry_on.pick_up()
    await asyncio.gather(*carry_on._running)
    return n


class Hands:
    @carry_on.keeps_steps
    async def use(self, tool_name, arguments):
        if tool_name == "dies":
            raise asyncio.CancelledError
        return {"success": tool_name != "fails"}


def test_nothing_is_left_once_it_is_done(fresh):
    token = carry_on.begin("整理下载目录", source="chat")
    assert [e["message"] for e in on_disk(fresh)] == ["整理下载目录"]
    carry_on.end(token)
    assert on_disk(fresh) == []


@pytest.mark.parametrize("source", ["ambient", "active_perception"])
def test_what_nobody_asked_for_is_not_kept(source):
    assert carry_on.begin("看看有什么", source=source) is None


def test_a_step_inside_something_is_not_a_second_thing(fresh):
    token = carry_on.begin("外面这件", source="chat")
    assert carry_on.begin("里面一步", source="chat") is None
    assert len(on_disk(fresh)) == 1
    carry_on.end(token)


async def test_it_goes_on_knowing_which_steps_were_done(asked, told, fresh):
    carry_on.begin("把三个文件发给小王", source="chat", session_id="s1")
    await Hands().use("files__copy", {"to": "a"})
    await Hands().use("fails", {})
    with pytest.raises(asyncio.CancelledError):
        await Hands().use("dies", {"to": "b"})
    the_backend_dies()

    assert await pick_up_and_finish() == 1
    (request,) = asked
    assert request["source"] == "carry_on" and request["session_id"] == "s1"
    assert "把三个文件发给小王" in request["message"]
    assert 'files__copy {"to": "a"} → 做成了' in request["message"]
    assert "fails  → 没做成" in request["message"]
    assert 'dies {"to": "b"} → 不知道做没做完' in request["message"]
    assert told == [("接着做完了", "")]
    assert on_disk(fresh) == []


async def test_the_answer_goes_back_to_the_device_that_asked(asked, told):
    carry_on.begin("帮我订闹钟", source="android_task_submit", device_id="phone-1")
    the_backend_dies()
    await pick_up_and_finish()
    assert asked[0]["device_id"] == "phone-1" and told[0][1] == "phone-1"


async def test_an_old_one_is_told_not_done(asked, told, monkeypatch):
    carry_on.begin("把灯打开", source="chat")
    the_backend_dies()
    now = time.time()
    monkeypatch.setattr(carry_on.time, "time", lambda: now + carry_on.STILL_FRESH_S + 5)
    await pick_up_and_finish()
    assert asked == [] and "把灯打开" in told[0][0]


async def test_what_dies_again_is_not_tried_a_third_time(asked, told):
    carry_on.begin("跑那个脚本", source="chat")
    the_backend_dies()
    entry = carry_on.get_unfinished().left[0]
    carry_on.get_unfinished().take_left()
    carry_on.get_unfinished().drop(entry["id"])
    carry_on.begin(carry_on._asked_again(entry), source=carry_on.SOURCE)
    the_backend_dies()
    await pick_up_and_finish()
    assert asked == [] and "跑那个脚本" in told[0][0] and "交代的这件事" not in told[0][0]


async def test_dying_before_it_was_picked_up_loses_nothing(fresh, asked, told):
    carry_on.begin("第一件", source="chat")
    the_backend_dies()
    carry_on.get_unfinished()  # 起来了,还没来得及接手,别的事先开始了
    carry_on.begin("第二件", source="chat")
    the_backend_dies()
    assert {e["message"] for e in carry_on.get_unfinished().left} == {"第一件", "第二件"}


def test_a_broken_file_does_not_stop_the_start(fresh):
    fresh.write_text("{坏的", encoding="utf-8")
    assert carry_on.get_unfinished().left == []


async def test_the_real_front_door_keeps_it_while_it_runs(fresh, monkeypatch):
    from core.desktop_presence_runtime import DesktopPresenceRuntime

    runtime = DesktopPresenceRuntime()
    seen = []

    class Brain:
        async def process(self, *a, **kw):
            seen.append([e["message"] for e in on_disk(fresh)])
            return {"success": True, "response": "好"}

    monkeypatch.setattr(runtime, "_get_openclawd", lambda: Brain(), raising=False)
    monkeypatch.setattr("core.openclawd.get_openclawd", lambda: Brain())
    await runtime.handle_request(message="真门口这句", source="chat", session_id="s9")
    assert seen == [["真门口这句"]]
    assert on_disk(fresh) == []


def test_the_real_tool_dispatch_is_the_one_that_keeps_steps():
    from core.openclawd import OpenClawd

    assert OpenClawd._dispatch_tool_call.__wrapped__.__name__ == "_dispatch_tool_call"


@pytest.mark.parametrize("already", [True, False])
async def test_the_conversation_keeps_his_words_not_the_wrapping(monkeypatch, already):
    """接着做时交给智能体的那段话外面包着交代;进对话、上面板的只该是他的原话,而且只有一遍。"""
    from core import session_memory_facade as facade

    history = [{"role": "user", "content": "订票"}, {"role": "assistant", "content": "连不上"}] if already else []

    class Sessions:
        def get_full_history(self, _sid):
            return history

        async def ensure_session(self, *_a, **_kw):
            return None

        async def add_message(self, _sid, role, content, **_kw):
            history.append({"role": role, "content": content})

    monkeypatch.setattr(facade, "get_session_manager", lambda: Sessions())
    again = carry_on._asked_again({"message": "订票", "at": 0.0, "steps": []})
    await facade.record_session_turn(conversation_session_id="s1", role="user", content=again)
    assert [t["content"] for t in history if t["role"] == "user"] == ["订票"]
