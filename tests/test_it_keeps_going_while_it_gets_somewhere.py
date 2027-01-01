"""操作电脑:有进展就一直做、卡住才停;写出一个动作就做一个;一直盯着屏幕;嘴上说的是此刻正在做的。"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import types

import pytest

Image = pytest.importorskip("PIL.Image")
from PIL import ImageDraw  # noqa: E402

import core.voice_call_agent as vca  # noqa: E402
from core import change_of_mind as com  # noqa: E402
from core.computer_use_loop import ComputerUseLoop  # noqa: E402
from core.computer_use_thought import Thought, _Written  # noqa: E402
from core.perception import screen_now  # noqa: E402
from core.perception.desktop_perception_store import get_desktop_perception_store  # noqa: E402
from core.perception.screen_now import Pace, ScreenNow  # noqa: E402
from core.system_api import opening  # noqa: E402
from tests.test_it_acts_first_and_listens_while_acting import screen  # noqa: E402,F401


class Pages:
    """一叠页。``turn(现在第几页, 动作)`` 说下一页是第几页;``video``:角上有一块一直在动。"""

    def __init__(self, turn, video=False):
        self.turn, self.video, self.at, self.did, self.born = turn, video, 0, [], time.monotonic()
        self.frame = 0

    def picture(self):
        img = Image.new("RGB", (800, 600), "white")
        d = ImageDraw.Draw(img)
        d.rectangle((100, 100, 100 + 37 * (self.at % 17), 300 + 20 * (self.at % 11)), fill="black")
        if self.video:
            self.frame += 1
            d.rectangle((640, 448, 799, 599), fill=("black", "gray", "white")[self.frame % 3])
        return img

    async def act(self, action, params, _node):
        self.did.append(action)
        self.at = self.turn(self.at, {"action": action, **params})
        return {"success": True}


class Writer:
    """一点点写:``replies`` 每一条是若干 ``(写之前等几秒, 一段字)``,或者一个动作清单;写完了最后一条就重复它。"""

    def __init__(self, *replies):
        self.replies, self.asked, self.finished = list(replies), [], 0

    async def chat(self, *, messages, stream=None, **_):
        self.asked.append(messages[-1]["content"][0]["text"])
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if not isinstance(reply[0], tuple):
            reply = [(0.0, json.dumps(reply, ensure_ascii=False))]
        whole = ""
        for wait, piece in reply:
            await asyncio.sleep(wait)
            whole += piece
            if stream is not None:
                stream.feed(piece)
        self.finished += 1
        return types.SimpleNamespace(content=whole)


NEXT = {"action": "press_key", "key": "pagedown", "reason": "翻下一页"}
DONE = {"action": "done", "result": "ok"}


@pytest.fixture(autouse=True)
def fresh_pace(monkeypatch):
    monkeypatch.setattr(screen_now, "_pace", Pace())
    monkeypatch.delenv("GALAXY_CU_MAX_STEPS", raising=False)
    monkeypatch.delenv("GALAXY_CU_SETTLE_S", raising=False)


@pytest.fixture(autouse=True)
async def overlay(screen):  # noqa: F811
    """覆盖层隔几秒送一张来,感知才算开着。"""
    store = get_desktop_perception_store()
    frame = store.snapshot_media()["screen_b64"]

    async def keep_sending():
        while True:
            await asyncio.sleep(2)
            store.update_frame(frame, mime="image/jpeg", source="screen")

    sending = asyncio.ensure_future(keep_sending())
    yield
    sending.cancel()


def loop_on(pages, model):
    loop = ComputerUseLoop(router=model, act_fn=pages.act)
    loop._eyes._grab = pages.picture
    return loop


# ── 看进展 ────────────────────────────────────────────────────────────────────


async def test_the_same_key_over_and_over_is_fine_while_the_pages_keep_turning(monkeypatch):
    monkeypatch.setenv("GALAXY_CU_SETTLE_S", "0.13")
    pages, model = Pages(lambda at, _a: at + 1), Writer(*[[NEXT]] * 25, [DONE])
    result = await loop_on(pages, model).run("翻到最后")
    assert result["stop_reason"] == "done" and len(pages.did) == 25, result
    assert "更早的(共 17 步)" in model.asked[-1]


async def test_trying_things_that_do_nothing_is_told_to_the_model_then_stops():
    pages = Pages(lambda at, _a: at)
    model = Writer(*[[{"action": "click", "x": 40 * i, "y": 500}] for i in range(1, 20)])
    result = await loop_on(pages, model).run("打开设置")
    assert result["stop_reason"] == "stuck" and not result["success"] and len(pages.did) == 6
    assert "画面没变" in model.asked[1] and "换一个办法" not in model.asked[1] and "换一个办法" in model.asked[2]


async def test_going_back_and_forth_between_two_pages_is_not_progress():
    pages = Pages(lambda at, _a: 1 - at)
    model = Writer(*[[{"action": "click", "x": 40 * i, "y": 500}] for i in range(1, 20)])
    result = await loop_on(pages, model).run("打开设置")
    assert result["stop_reason"] == "stuck" and len(pages.did) <= 7
    assert "又回到了之前的样子" in model.asked[-1]


async def test_a_video_in_the_corner_is_not_progress():
    pages = Pages(lambda at, _a: at, video=True)
    model = Writer(*[[(0.8, json.dumps([{"action": "click", "x": 40 * i, "y": 500}]))] for i in range(1, 30)])
    result = await asyncio.wait_for(loop_on(pages, model).run("打开设置"), 50)
    assert result["stop_reason"] == "stuck" and len(pages.did) <= 11, result


async def test_pages_that_differ_only_in_their_number_still_count(monkeypatch):
    monkeypatch.setenv("GALAXY_CU_SETTLE_S", "0.13")
    pages, model = Pages(lambda at, _a: at + 1), Writer(*[[NEXT]] * 12, [DONE])

    def picture():
        img = Image.new("RGB", (800, 600), "white")
        ImageDraw.Draw(img).text((60, 60), str(10 + pages.at), fill="black", font_size=24)
        return img

    pages.picture = picture
    result = await loop_on(pages, model).run("一页页确认")
    assert result["stop_reason"] == "done" and len(pages.did) == 12, result


def test_the_page_behind_a_loading_screen_counts():
    from core.computer_use_thought import Headway

    way = Headway(lambda a, b: 0 if a == b else 2)
    way.look("第 1 页", False)
    for n in range(2, 12):  # 每次点完先看到同一个「加载中」,再看一眼才是新的一页
        way.look("加载中", True)
        way.look(f"第 {n} 页", False)
        assert way.idle == 0 and way.after == ""
    way.look("加载中", True)
    assert way.idle == 1 and way.after == "画面又回到了之前的样子"


async def test_a_limit_the_person_set_still_counts(monkeypatch):
    monkeypatch.setenv("GALAXY_CU_MAX_STEPS", "3")
    result = await loop_on(Pages(lambda at, _a: at + 1), Writer([NEXT])).run("翻")
    assert result["stop_reason"] == "max_steps" and len(result["steps"]) == 3


async def test_the_turn_clock_stands_still_while_it_works_on_the_desktop(monkeypatch):
    from core import human_wait
    from core.openclawd import OpenClawd

    async def slow(_instruction):
        await asyncio.sleep(0.5)
        return {"success": True, "stop_reason": "done", "steps": []}

    monkeypatch.setattr("core.computer_use_loop.run_computer_use_task", slow)
    call = OpenClawd._dispatch_computer_use_tool(
        types.SimpleNamespace(), "computer_use__run", {"instruction": "开记事本"}
    )
    await human_wait.run_within(call, 0.2)  # 平时 0.2 秒就掐了


# ── 写出一个做一个 ────────────────────────────────────────────────────────────


async def test_it_acts_on_the_first_action_while_the_model_is_still_writing():
    pages = Pages(lambda at, _a: at + 1)
    first_done = []

    async def act(action, params, node):
        first_done.append(time.monotonic())
        return await pages.act(action, params, node)

    text = json.dumps([NEXT, DONE], ensure_ascii=False)
    cut = text.index("}") + 1
    model = Writer([(0.1, text[:cut]), (1.5, text[cut:])], [DONE])
    loop = ComputerUseLoop(router=model, act_fn=act)
    loop._eyes._grab = pages.picture
    t0 = time.monotonic()
    result = await loop.run("翻一页")
    assert result["stop_reason"] == "done" and first_done[0] - t0 < 1.0


def test_only_whole_actions_are_taken_and_only_when_the_reply_is_actions():
    def by_letter(text):
        w = _Written()
        return [a for ch in text for a in w.feed(ch)]

    two = json.dumps([{**NEXT, "reason": '括号 } ] 也不怕 " '}, DONE], ensure_ascii=False)
    assert [a["action"] for a in by_letter(two)] == ["press_key", "done"]
    assert [a["action"] for a in by_letter("```json\n" + two + "\n```")] == ["press_key", "done"]
    assert [a["action"] for a in by_letter(f"<think>先 {json.dumps(DONE)}</think>\n{two}")] == ["press_key", "done"]
    assert by_letter("我不会用 " + two) == [] and by_letter('{"actions": ' + two + "}") == []
    assert by_letter(two[:30]) == []


async def test_when_the_model_is_swapped_midway_nothing_is_done_twice():
    async def ask(sink):
        sink.feed(json.dumps([NEXT])[:-1])
        await asyncio.sleep(0.05)
        sink.reset()
        sink.feed(json.dumps([NEXT, DONE]))
        return [NEXT, DONE]

    taken = Thought(ask)
    assert (await taken.next())["action"] == "press_key"
    assert await taken.next() is None, "头一步已经做了,换了一家从头写的不能接着做"
    waited = Thought(ask)
    await asyncio.sleep(0.1)
    assert [(await waited.next())["action"], (await waited.next())["action"], await waited.next()] == [
        "press_key",
        "done",
        None,
    ]


# ── 一直盯着 ──────────────────────────────────────────────────────────────────


async def test_a_page_that_changed_while_the_model_was_thinking_is_looked_at_again():
    pages = Pages(lambda at, _a: at + 1)
    pages.picture = lambda real=pages.picture: (
        Image.new("RGB", (800, 600), "navy") if time.monotonic() - pages.born > 0.4 else real()
    )
    model = Writer([(3.0, json.dumps([{"action": "click", "x": 9, "y": 9}]))], [DONE])
    t0 = time.monotonic()
    result = await loop_on(pages, model).run("x")
    assert result["stop_reason"] == "done" and pages.did == [] and len(model.asked) == 2
    assert model.finished == 1 and time.monotonic() - t0 < 2.5, "老画面上的那段想法停掉,不等它写完"


async def test_waiting_ends_as_soon_as_the_screen_changes():
    pages = Pages(lambda at, _a: at)
    pages.picture = lambda real=pages.picture: (
        Image.new("RGB", (800, 600), "navy") if time.monotonic() - pages.born > 1.0 else real()
    )
    model = Writer([{"action": "wait", "seconds": 30}], [DONE])
    t0 = time.monotonic()
    result = await loop_on(pages, model).run("等它装完")
    assert result["stop_reason"] == "done" and time.monotonic() - t0 < 4


async def test_it_learns_how_fast_this_computer_answers():
    pace = Pace()
    assert pace.nothing_happens() == 0.6
    for _ in range(3):
        pace.saw(1.2, 2.0)
    assert pace.nothing_happens() == pytest.approx(1.8) and pace.longest() == pytest.approx(6.0)
    quick = Pace()
    for _ in range(3):
        quick.saw(0.12, 0.24)
    assert quick.nothing_happens() == 0.3
    pages = Pages(lambda at, _a: at)
    eyes = ScreenNow(pages.picture, quick)
    await eyes.look()
    t0 = time.monotonic()
    await eyes.settle()
    assert time.monotonic() - t0 < 0.55


async def test_a_video_does_not_make_every_step_wait_but_turning_pages_is_not_a_video():
    pages = Pages(lambda at, _a: at + 1, video=True)
    eyes, took = ScreenNow(pages.picture), []
    await eyes.look()
    for _ in range(6):  # 一路在翻页,角上一直在放
        pages.at += 1
        t0 = time.monotonic()
        await eyes.settle()
        took.append(time.monotonic() - t0)
    assert took[0] > 1.0 and max(took[1:]) < 0.8, took
    busy = {i for i in eyes._alone if eyes._alone_now(i, time.monotonic()) >= screen_now._ALONE}
    cols = -(-200 // 16)
    assert busy and all(i % cols >= 9 and i // cols >= 6 for i in busy), "只有角上那一块算自己在动"


# ── 直接打开 ──────────────────────────────────────────────────────────────────


def test_what_may_be_opened_directly(tmp_path, monkeypatch):
    for name in ("说明.pdf", "a.bat", "b.ps1", "c.lnk", "d.exe"):
        (tmp_path / name).write_text("x")
    (tmp_path / "藏起来.pdf").symlink_to(tmp_path / "d.exe")
    assert opening.what_to_open("https://example.com/a?b=1") == ("https://example.com/a?b=1", "")
    assert opening.what_to_open("example.com") == ("https://example.com", "")
    assert opening.what_to_open(str(tmp_path / "说明.pdf"))[0].endswith("说明.pdf")
    assert opening.what_to_open(str(tmp_path))[0] == str(tmp_path)
    for bad in (
        "",
        "file:///etc/passwd",
        "ms-settings:x",
        "\\\\server\\share\\a.pdf",
        "notepad.exe /p a",
        str(tmp_path / "没有.pdf"),
        *(str(tmp_path / n) for n in ("a.bat", "b.ps1", "c.lnk", "d.exe", "藏起来.pdf")),
    ):
        assert opening.what_to_open(bad)[0] == "" and opening.what_to_open(bad)[1], bad
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(opening, "_apps", {})
    asked = []
    found = {
        "记事本": "shell:AppsFolder\\N",
        "google chrome": "shell:AppsFolder\\C",
        "chrome 远程桌面": "shell:AppsFolder\\R",
    }
    monkeypatch.setattr(opening, "_ask_windows", lambda: asked.append(1) or found)
    assert opening.what_to_open("记事本")[0] == "shell:AppsFolder\\N"
    assert opening.what_to_open("Google Chrome.exe")[0] == "shell:AppsFolder\\C" and len(asked) == 1
    assert "没有叫" in opening.what_to_open("photoshop")[1]


@pytest.mark.skipif(sys.platform != "win32", reason="要真的 Windows")
async def test_on_windows_a_program_opens_by_its_name(monkeypatch):
    """整条路真走一遍:模型说打开 → 问开始菜单 → 仲裁器 → 系统接口 → 程序真的起来了。"""
    import psutil

    def running():
        return {p.pid for p in psutil.process_iter(["name"]) if "notepad" in (p.info["name"] or "").lower()}

    monkeypatch.setenv("GALAXY_AUTONOMY", "autonomous")
    apps = await asyncio.to_thread(opening._ask_windows)
    assert apps, "开始菜单里一个程序都没问到"
    [name, *_] = [n for n in apps if "notepad" in n] or pytest.fail(f"没有记事本:{sorted(apps)}")
    before, model = running(), Writer([{"action": "open", "target": name}], [DONE])
    try:
        result = await ComputerUseLoop(router=model).run("打开记事本")
        assert result["steps"][0]["success"], result
        for _ in range(50):
            if running() - before:
                return
            await asyncio.sleep(0.2)
        pytest.fail("说打开了,其实没有")
    finally:
        for pid in running() - before:
            psutil.Process(pid).kill()


# ── 说的跟做的对上 ────────────────────────────────────────────────────────────


async def test_every_step_is_told_to_the_one_who_is_talking():
    course, heard = com.Course(), []
    course.on_doing = heard.append
    model = Writer(
        [NEXT], [{"action": "click", "x": 9, "y": 9, "reason": "正在点开设置"}], [{"action": "wait"}], [DONE]
    )
    with com.on_course(course):
        await loop_on(Pages(lambda at, _a: at + 1), model).run("x")
    assert heard[:3] == ["翻下一页", "点开设置", "等一下"]


async def test_on_a_call_it_says_what_it_is_doing_now_not_what_it_did_before(monkeypatch):
    monkeypatch.setattr(vca, "_NARRATE_S", 0.2)
    said, lines = [], []

    class Session:
        async def send_note(self, note):
            said.append(note)
            return True

    class Center:
        async def handle_request(self, *_a, **_k):
            await asyncio.sleep(30)

    monkeypatch.setattr("core.desktop_presence_runtime.get_desktop_presence_runtime", lambda: Center())
    monkeypatch.setattr(vca.CallAgent, "_tell_device", lambda self, text, *a, **k: lines.append(text))
    agent = vca.CallAgent("", "t", Session(), source=vca.DESKTOP_SOURCE)
    agent._start("订票")
    [task] = agent.tasks.values()
    lines.clear()
    agent._responding = True  # 它自己正说着话
    for step in ("打开网页", "填日期", "选座位"):
        task.course.doing(step)
    await asyncio.sleep(0.5)
    assert said == [] and lines == ["正在打开网页", "正在填日期", "正在选座位"]
    agent._responding = False
    await asyncio.sleep(0.5)
    assert len(said) == 1 and "选座位" in said[0] and "填日期" not in said[0]
    assert agent._status()["tasks"][0]["now"] == "选座位"
    task.state = "done"
    agent._responding = False
    await asyncio.sleep(0.8)
    assert len(said) == 1 and agent._status()["tasks"][0]["now"] == ""
