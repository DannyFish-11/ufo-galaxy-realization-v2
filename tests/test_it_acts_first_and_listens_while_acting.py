"""操作电脑:看一眼能连着做几步就做几步,每步之前自己比一比现场;人一开口手先停,改口当场改。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import time
import types

import pytest

Image = pytest.importorskip("PIL.Image")
from PIL import ImageDraw  # noqa: E402

import core.voice_call_agent as vca  # noqa: E402
from core import change_of_mind as com  # noqa: E402
from core.computer_use_loop import ComputerUseLoop  # noqa: E402
from core.perception.desktop_perception_store import get_desktop_perception_store  # noqa: E402
from core.voice_duplex_adapters import DuplexEvent, DuplexEventType  # noqa: E402

FIELDS = {"name": (200, 100), "date": (200, 200), "save": (400, 400)}


class Form:
    """一张表单。``popup``:点了姓名框就在「保存」上盖一个弹窗。"""

    def __init__(self, popup=False):
        self.did, self.at, self.text, self.popup, self.covered = [], "", {}, popup, False

    def picture(self):
        img = Image.new("RGB", (800, 600), "white")
        d = ImageDraw.Draw(img)
        for name, (x, y) in FIELDS.items():
            d.rectangle((x - 60, y - 15, x + 60, y + 15), outline="black", fill="lightgray")
            d.text((x - 50, y - 6), self.text.get(name, name), fill="black")
        if self.covered:
            d.rectangle((300, 300, 500, 500), fill="black")
        return img

    async def act(self, action, params, _node):
        self.did.append(
            params.get("text")
            or next(
                (n for n, (x, y) in FIELDS.items() if abs(x - params.get("x", -99)) < 60 and abs(y - params["y"]) < 15),
                action,
            )
        )
        if action == "click":
            self.at, self.covered = self.did[-1], self.popup
        elif action == "type":
            self.text[self.at] = params["text"]
        return {"success": True}


def click(name):
    return {"action": "click", "x": FIELDS[name][0], "y": FIELDS[name][1]}


def typed(text):
    return {"action": "type", "text": text}


DONE = {"action": "done", "result": "ok"}


class Model:
    def __init__(self, *replies, takes=0.0):
        self.replies, self.asked, self.takes = list(replies), [], takes

    async def chat(self, *, messages, **_):
        self.asked.append(messages[-1]["content"][0]["text"])
        reply = json.dumps(self.replies.pop(0), ensure_ascii=False)
        await asyncio.sleep(self.takes)
        return types.SimpleNamespace(content=reply)


@pytest.fixture(autouse=True)
def screen(monkeypatch):
    async def no_size(_node):
        return None

    monkeypatch.setattr("core.computer_use_loop._screen_size_via_node", no_size)
    out = io.BytesIO()
    Image.new("RGB", (8, 8)).save(out, "JPEG")
    store = get_desktop_perception_store()
    store.resume()
    store.update_frame(base64.b64encode(out.getvalue()).decode(), mime="image/jpeg", source="screen")
    yield
    store.pause()
    store.resume()


def loop_on(form, model):
    loop = ComputerUseLoop(router=model, act_fn=form.act)
    loop._eyes._grab = form.picture
    return loop


async def test_one_look_is_enough_for_what_is_already_on_the_screen():
    form = Form()
    model = Model([click("name"), typed("小王"), click("date"), typed("1月3日"), click("save")], [DONE])
    result = await loop_on(form, model).run("填好保存")
    assert result["stop_reason"] == "done", result
    assert form.did == ["name", "小王", "date", "1月3日", "save"]
    assert len(model.asked) == 2  # 看一眼做五步,再看一眼核对


async def test_something_in_the_way_makes_it_look_again():
    form = Form(popup=True)
    model = Model([click("name"), click("save")], [{"action": "press_key", "key": "esc"}], [DONE])
    result = await loop_on(form, model).run("保存")
    assert form.did == ["name", "press_key"], "弹窗盖住了,不能照着旧画面点下去"
    assert result["stop_reason"] == "done"


async def test_it_does_not_call_it_done_without_looking():
    model = Model([click("save"), DONE], [DONE])
    result = await loop_on(Form(), model).run("保存")
    assert result["stop_reason"] == "done" and len(model.asked) == 2


async def test_without_its_own_eyes_it_goes_one_step_at_a_time():
    form = Form()

    async def seen():
        return get_desktop_perception_store().snapshot_media()["screen_b64"]

    model = Model([click("name"), typed("小王")], [typed("小王")], [DONE])
    await ComputerUseLoop(router=model, act_fn=form.act, perceive_fn=seen).run("填名字")
    assert form.did == ["name", "小王"] and len(model.asked) == 3


async def test_a_change_of_mind_drops_the_thought_it_was_having():
    form, course = Form(), com.Course()
    model = Model([click("date"), typed("明天")], [click("date"), typed("后天")], [DONE], takes=0.4)
    with com.on_course(course):
        run = asyncio.ensure_future(loop_on(form, model).run("日期填明天"))
    while not model.asked:
        await asyncio.sleep(0.01)
    course.say("不对,是后天")
    result = await run
    assert form.did == ["date", "后天"] and result["stop_reason"] == "done"
    assert "不对,是后天" in model.asked[1] and course.unheard == []


async def test_its_hand_stops_in_the_air_while_you_speak():
    form, course = Form(), com.Course()
    model = Model([click("name"), typed("小王")], [DONE])
    course.hold()
    with com.on_course(course):
        run = asyncio.ensure_future(loop_on(form, model).run("填名字"))
    await asyncio.sleep(1.2)
    assert model.asked and form.did == []
    course.go()  # 没别的意思:接着做
    await run
    assert form.did == ["name", "小王"]


async def test_background_talk_cannot_hold_it_forever(monkeypatch):
    monkeypatch.setattr(com, "_HOLD_S", 0.2)
    course = com.Course()
    t0 = time.monotonic()
    course.hold()
    course.hold()
    await course.clear_to_act()
    assert time.monotonic() - t0 < 0.4


# ── 说话那一头 ────────────────────────────────────────────────────────────


class Session:
    config = types.SimpleNamespace(tools=None)

    def __init__(self):
        self.notes = []

    async def send_note(self, text):
        self.notes.append(text)
        return True


class Center:
    """``listens``:做的过程中听不听得进改口。"""

    def __init__(self, listens=True, seconds=0.3):
        self.jobs, self.listens, self.seconds = [], listens, seconds

    async def handle_request(self, *, message, **_):
        self.jobs.append(message)
        heard, end = [], time.monotonic() + self.seconds
        while time.monotonic() < end:
            await asyncio.sleep(0.02)
            if self.listens and com.take_in(heard):
                end = time.monotonic() + self.seconds
        return {"success": True, "response": f"做好了:{message} {heard[-1]['content'][:6] if heard else ''}"}


def talk(monkeypatch, center, verdicts):
    async def judge(text, *_):
        return verdicts[text]

    monkeypatch.setattr(vca, "_judge", judge)
    monkeypatch.setattr("core.desktop_presence_runtime.get_desktop_presence_runtime", lambda: center)
    monkeypatch.setattr(vca, "_said_before", lambda _t: [])
    return vca.CallAgent("", "t", Session(), source=vca.DESKTOP_SOURCE)


async def says(agent, text, wait=0.1):
    await agent.on_event(DuplexEvent(DuplexEventType.USER_SPEECH_STARTED))
    held = [t.course._free_at > 0 for t in agent._running()]
    await agent.on_event(DuplexEvent(DuplexEventType.FINAL_TRANSCRIPT, text=text))
    await asyncio.sleep(wait)
    return held


async def test_changing_your_mind_changes_the_running_task(monkeypatch):
    center = Center()
    agent = talk(monkeypatch, center, {"订明天的票": "do", "今天真冷": "", "不对,后天的": "change"})
    await says(agent, "订明天的票")
    assert await says(agent, "今天真冷", wait=0.02) == [True]
    assert [t.course._free_at for t in agent._running()] == [0.0]  # 不相干:接着做
    await says(agent, "不对,后天的", wait=0.6)
    assert center.jobs == ["订明天的票"], "不能另起一件"
    assert len(agent.session.notes) == 1 and "不对,后天的" in agent.session.notes[0]


@pytest.mark.parametrize("seconds", [0.25, 5.0])  # 做完才发现有话没听到 / 卡在长步骤里
async def test_a_task_that_cannot_listen_is_done_over(monkeypatch, seconds):
    monkeypatch.setattr(vca, "HEAR_WITHIN_S", 0.4)
    center = Center(listens=False, seconds=seconds)
    agent = talk(monkeypatch, center, {"订明天的票": "do", "不对,后天的": "change"})
    await says(agent, "订明天的票")
    await says(agent, "不对,后天的", wait=0.5)
    assert len(center.jobs) == 2 and "订明天的票" in center.jobs[1] and "不对,后天的" in center.jobs[1]
    assert agent.session.notes == [] or "后天" in agent.session.notes[0], "旧结果不报"
    agent._stop("")


async def test_the_main_loop_rethinks_and_leaves_the_rest_undone():
    from core.openclawd import OpenClawd

    course, did = com.Course(), []
    call = lambda n, d: {"id": n, "function": {"name": "book", "arguments": json.dumps({"day": d})}}  # noqa: E731
    replies = [([call("a", "明天"), call("b", "明天返程")], ""), ([call("c", "后天")], ""), ([], "订好了后天的")]
    book = {"type": "function", "function": {"name": "book", "parameters": {"type": "object", "properties": {}}}}

    class Router:
        async def chat_with_tools(self, *, messages, **_):
            calls, text = replies.pop(0)
            return types.SimpleNamespace(
                tool_calls=calls, content=text, input_tokens=0, output_tokens=0, model="m", provider="p"
            )

    agent = OpenClawd.__new__(OpenClawd)
    agent._get_router = lambda: Router()
    agent._compact_context_if_needed = lambda _m: None

    async def dispatch(name, args):
        did.append(args["day"])
        if len(did) == 1:
            course.say("不对,是后天")
        return {"success": True, "result": "ok"}

    agent._dispatch_tool_call = dispatch
    with com.on_course(course):
        out = await agent._react_loop([{"role": "user", "content": "订明天的票"}], [book], max_iterations=6)
    assert did == ["明天", "后天"], "改口以后,同一批里剩下的不做"
    assert "订好了后天的" in str(out) and course.unheard == []
