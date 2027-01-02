"""操作电脑:每一步看到的都是动手**之后**的画面。

覆盖层每 2 秒送一张屏幕画面来。只看那一张的话,点完 1 秒再看,看到的多半是点之前的屏幕 ——
模型以为没点中,同一处再点一遍,连点三次就被当成打转叫停。
"""

from __future__ import annotations

import base64
import io
import json
import time
import types

import pytest

Image = pytest.importorskip("PIL.Image")
from PIL import ImageDraw  # noqa: E402

from core.computer_use_loop import ComputerUseLoop  # noqa: E402
from core.perception import screen_now  # noqa: E402
from core.perception.desktop_perception_store import get_desktop_perception_store  # noqa: E402

W, H = 800, 600


class Desktop:
    """一块会反应的屏幕:三个按钮依次出现,点中才出下一个,反应要 ``lag`` 秒。"""

    SPOTS = [(100, 100), (600, 150), (300, 450)]

    def __init__(self, lag=0.15):
        self.lag, self.done, self.changed_at, self.clicks = lag, 0, 0.0, []

    def picture(self):
        shown = self.done if time.monotonic() >= self.changed_at else self.done - 1
        img = Image.new("RGB", (W, H), "white")
        if shown < len(self.SPOTS):
            x, y = self.SPOTS[shown]
            ImageDraw.Draw(img).rectangle((x - 30, y - 15, x + 30, y + 15), fill="red")
        return img

    async def act(self, action, params, _node):
        assert action == "click"
        self.clicks.append((params["x"], params["y"]))
        x, y = self.SPOTS[self.done] if self.done < len(self.SPOTS) else (-99, -99)
        if abs(params["x"] - x) <= 30 and abs(params["y"] - y) <= 15:
            self.done, self.changed_at = self.done + 1, time.monotonic() + self.lag
        return {"success": True}


class Model:
    """看图说话:红色在哪儿就点哪儿,没有红色就是做完了。"""

    async def chat(self, *, messages, **_):
        url = messages[-1]["content"][1]["image_url"]["url"]
        img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))).convert("RGB")
        r, g, _b = img.split()
        box = Image.merge("L", [g]).point(lambda v: 255 if v < 100 else 0).getbbox()
        if box is None:
            return types.SimpleNamespace(content=json.dumps({"action": "done", "result": "ok"}))
        x, y = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
        return types.SimpleNamespace(content=json.dumps({"action": "click", "x": x, "y": y}))


@pytest.fixture
def desk(monkeypatch):
    desk, store = Desktop(), get_desktop_perception_store()
    store.resume()
    monkeypatch.setattr("core.computer_use_loop.map_action_to_screen", lambda p, **_: (p, ""))
    monkeypatch.setattr("core.computer_use_loop._screen_size_via_node", _no_size)
    yield desk
    store.pause()
    store.resume()


async def _no_size(_node):
    return None


def perceive(desk):
    out = io.BytesIO()
    desk.picture().save(out, "JPEG")
    frame = base64.b64encode(out.getvalue()).decode()
    get_desktop_perception_store().update_frame(frame, mime="image/jpeg", source="screen")


def eyes(loop, grab):
    loop._eyes._grab = grab
    return loop


async def test_three_buttons_take_three_clicks(desk):
    perceive(desk)  # 覆盖层只送来过这一张,之后再没更新
    t0 = time.monotonic()
    result = await eyes(ComputerUseLoop(router=Model(), act_fn=desk.act), desk.picture).run("把红色的都点掉")
    assert result["stop_reason"] == "done", result
    assert len(desk.clicks) == 3, "看到的是旧画面就会重复点"
    assert time.monotonic() - t0 < 2.7, "画面反应完就走,不用每步都等满 1 秒"


async def test_without_its_own_eyes_it_waits_for_a_newer_picture(desk):
    """自己截不了屏时用覆盖层送来的,但要等到一张动手之后的。"""
    import asyncio

    def cannot():
        raise OSError("no screen grab here")

    async def overlay():
        while True:
            perceive(desk)
            await asyncio.sleep(1.2)

    feed = asyncio.ensure_future(overlay())
    await asyncio.sleep(0)
    result = await eyes(ComputerUseLoop(router=Model(), act_fn=desk.act), cannot).run("把红色的都点掉")
    feed.cancel()
    assert result["stop_reason"] == "done" and len(desk.clicks) == 3


async def test_it_does_not_look_when_the_person_turned_looking_off(desk):
    looked = []
    loop = eyes(ComputerUseLoop(router=Model(), act_fn=desk.act), lambda: looked.append(1) or desk.picture())
    get_desktop_perception_store().pause()
    assert (await loop.run("点一下"))["stop_reason"] == "no_perception"
    assert not looked and not desk.clicks


async def test_a_step_that_changes_nothing_does_not_wait_the_full_time(desk):
    perceive(desk)
    see = screen_now.ScreenNow(desk.picture)
    await see.look()
    t0 = time.monotonic()
    await see.settle(5.0)
    assert time.monotonic() - t0 < 1.5


async def test_a_shrunk_picture_still_clicks_the_right_spot(desk, monkeypatch):
    """给模型的图缩过,点下去要换回真实坐标;给它看的「你刚才点了哪儿」仍是它自己说的那个。"""
    monkeypatch.undo()
    monkeypatch.setenv("GALAXY_CU_MEMORY", "0")  # 别的测试留下的经验里也有 click(,会被当成这次的
    big = lambda: desk.picture().resize((W * 4, H * 4))  # noqa: E731 — 3200x2400 的屏幕
    perceive(desk)
    clicks, told = [], []

    async def act(action, params, node):
        clicks.append((params["x"], params["y"]))
        return await desk.act(action, {"x": params["x"] / 4, "y": params["y"] / 4}, node)

    class Listening(Model):
        async def chat(self, *, messages, **kw):
            told.append(messages[-1]["content"][0]["text"])
            return await super().chat(messages=messages, **kw)

    async def no_node(_node):
        return None  # 节点说不出屏幕多大,就按自己截到的算

    monkeypatch.setattr("core.computer_use_loop._screen_size_via_node", no_node)
    result = await eyes(ComputerUseLoop(router=Listening(), act_fn=act), big).run("把红色的都点掉")
    assert result["stop_reason"] == "done", result
    assert len(clicks) == 3 and clicks[0] == pytest.approx((400, 400), abs=12)
    said = json.loads(told[1].split("click(", 1)[1].split(") →", 1)[0])
    assert said["x"] == pytest.approx(400 * 1568 / 3200, abs=6), "历史里写成屏幕坐标,就跟它眼前的图对不上"


async def test_asking_the_desktop_node_how_big_the_screen_is_gets_through_the_gate(monkeypatch):
    """动作名写错会被白名单拦下来,坐标就一直不换算 —— 而且哪儿都不报错。"""
    from core import computer_use_loop as cul
    from core.node_action_permissions import evaluate_action_permission

    asked = []

    async def invoke(node, action, params, **_):
        asked.append(action)
        allowed = evaluate_action_permission(node, action).allowed
        return types.SimpleNamespace(success=allowed, error="", result={"width": 1920, "height": 1080})

    monkeypatch.setattr("core.node_invocation.invoke_node", invoke)
    assert await cul._screen_size_via_node(cul._DEFAULT_NODE) == (1920, 1080), asked


async def test_waiting_for_a_slow_page_is_not_going_in_circles(desk):
    perceive(desk)
    replies = [{"action": "wait", "seconds": 0.1}] * 4 + [{"action": "done", "result": "ok"}]

    class Patient:
        async def chat(self, **_):
            return types.SimpleNamespace(content=json.dumps(replies.pop(0)))

    result = await eyes(ComputerUseLoop(router=Patient(), act_fn=desk.act), desk.picture).run("等它打开")
    assert result["stop_reason"] == "done", result
