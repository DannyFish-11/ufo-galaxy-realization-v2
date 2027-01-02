"""操作电脑时手里有一份控件清单:点的是那个按钮,不是猜的坐标;看不清能放大;收不回来的先问人。"""

from __future__ import annotations

import base64
import io
import types

import pytest

Image = pytest.importorskip("PIL.Image")

from core import computer_use_loop as cul  # noqa: E402
from core import desktop_simple  # noqa: E402
from core.computer_use_dialects import map_action_to_screen, translate_sequence  # noqa: E402
from core.node_action_risk import pressing  # noqa: E402
from core.perception.screen_now import enlarge  # noqa: E402
from core.schemas.ui_element import UIBounds, UIElementNode, UIGraph  # noqa: E402
from tests.test_it_acts_first_and_listens_while_acting import screen  # noqa: E402,F401
from tests.test_it_keeps_going_while_it_gets_somewhere import (  # noqa: E402,F401
    DONE,
    Pages,
    Writer,
    fresh_pace,
    loop_on,
    overlay,
)


def node(ref, role, label, x, y, **more):
    return UIElementNode(node_id=ref, role=role, label=label, bounds=UIBounds(x=x, y=y, width=100, height=20), **more)


def window(read=1, extra=()):
    nodes = [
        node(f"{read}.0", "button", "保存(S)", 20, 20),
        node(f"{read}.1", "edit", "标题", 20, 60, editable=True),
        node(f"{read}.2", "button", "删除", 20, 100),
        *extra,
    ]
    root = UIElementNode(role="window", label="记事", bounds=UIBounds(x=0, y=0, width=400, height=300), children=nodes)
    return UIGraph(root=root, app="记事")


@pytest.fixture
def front(monkeypatch):
    """每读一次,凭证都换新的。"""
    state = types.SimpleNamespace(reads=0, graph=window)

    async def controls_in_front(*_a):
        state.reads += 1
        return state.graph(state.reads) if state.graph else None

    monkeypatch.setattr(cul, "controls_in_front", controls_in_front)
    monkeypatch.setattr("core.desktop_automation.controls_in_front", controls_in_front)
    return state


@pytest.fixture
def asked(monkeypatch):
    got = types.SimpleNamespace(what=[], yes=False)

    async def request_approval(*, key, target="", what="", **_):
        got.what.append(what)
        return types.SimpleNamespace(approved=got.yes, reason="他说不要")

    monkeypatch.setattr("core.approval_gate.request_approval", request_approval)
    return got


class Recorder(Pages):
    async def act(self, action, params, _node):
        await super().act(action, params, _node)
        self.params = [*getattr(self, "params", []), params]
        return {"success": True}


# ── 云端那条循环 ──────────────────────────────────────────────────────────────


async def test_the_model_gets_the_list_and_presses_by_number(front, asked):
    pages = Recorder(lambda at, _a: at + 1)
    type_it = {"action": "type", "on": "标题", "text": "你好"}
    model = Writer([{"action": "click", "on": 1, "reason": "保存"}], [type_it], [DONE])
    result = await loop_on(pages, model).run("存一下")
    assert result["stop_reason"] == "done", result
    assert pages.did == ["find_and_click", "find_and_type"]
    assert pages.params == [
        {"ref": "1.0", "name": "保存(S)"},
        {"ref": "2.1", "name": "标题", "text": "你好"},
    ]
    assert '"on":2' in model.asked[0] and "[1] button 保存(S) (70,30)" in model.asked[0]
    assert '"on": "保存(S)"' in model.asked[1]  # 步骤史里写名字:编号下一眼就不是它了
    assert not asked.what


async def test_what_is_not_on_the_list_is_said_and_not_clicked(front):
    pages = Recorder(lambda at, _a: at + 1)
    model = Writer([{"action": "click", "on": 9}], [DONE])
    await loop_on(pages, model).run("点第九个")
    assert not pages.did and "清单上没有「9」" in model.asked[1]


async def test_without_a_list_it_works_from_the_picture_as_before(front):
    front.graph = None
    pages = Recorder(lambda at, _a: at + 1)
    model = Writer([{"action": "click", "x": 30, "y": 500}], [DONE])
    await loop_on(pages, model).run("点那里")
    assert pages.did == ["click"] and "能动手的控件" not in model.asked[0]


@pytest.mark.parametrize("click", [{"on": 3}, {"x": 60, "y": 110}])
async def test_a_button_that_cannot_be_taken_back_is_asked_about_first(front, asked, click):
    pages = Recorder(lambda at, _a: at + 1)
    model = Writer([{"action": "click", **click}], [DONE])
    await loop_on(pages, model).run("删掉它")
    assert not pages.did and "在「记事」里按「删除」" in asked.what[0] and "要他点头" in model.asked[1]
    asked.yes = True
    model = Writer([{"action": "click", **click}], [DONE])
    await loop_on(pages, model).run("删掉它")
    assert len(pages.did) == 1


async def test_pressing_the_same_button_in_vain_is_noticed_though_the_tickets_change(front):
    pages = Recorder(lambda at, _a: at)
    result = await loop_on(pages, Writer([{"action": "click", "on": 1}])).run("存一下")
    assert result["stop_reason"] == "loop_detected" and len(pages.did) == 2


async def test_looking_closer_brings_the_enlarged_picture_to_the_model(front):
    pages, pictures = Recorder(lambda at, _a: at + 1), []
    model = Writer([{"action": "zoom", "region": [100, 100, 200, 150]}], [{"action": "click", "on": 1}], [DONE])
    chat = model.chat

    async def see(*, messages, **more):
        pictures.append([p["image_url"]["url"] for p in messages[-1]["content"] if p["type"] == "image_url"])
        return await chat(messages=messages, **more)

    model.chat = see
    result = await loop_on(pages, model).run("看清楚再点")
    assert result["stop_reason"] == "done" and pages.did == ["find_and_click"]
    assert [len(p) for p in pictures] == [1, 2, 1]  # 放大的那一张只跟着下一次问
    closer = Image.open(io.BytesIO(base64.b64decode(pictures[1][1].split(",")[1])))
    assert closer.size == (400, 200)


async def test_only_ever_looking_closer_ends(front):
    pages = Recorder(lambda at, _a: at)
    result = await loop_on(pages, Writer([{"action": "zoom", "region": [0, 0, 50, 50]}])).run("看看")
    assert result["stop_reason"] == "stuck" and not pages.did


def test_enlarging_takes_from_the_picture_that_was_not_shrunk():
    whole = Image.new("RGB", (3136, 1764), "white")
    whole.paste("black", (200, 200, 300, 300))
    small = io.BytesIO()
    whole.resize((1568, 882)).save(small, "JPEG")
    shot = base64.b64encode(small.getvalue()).decode()
    part = Image.open(io.BytesIO(base64.b64decode(enlarge(shot, [100, 100, 150, 150], whole))))
    assert part.size == (400, 400) and part.convert("L").getextrema()[1] < 60  # 正好是那块黑的
    assert enlarge(shot, [150, 150, 100, 100], whole) is None and enlarge(shot, None) is None


def test_dragging_is_said_one_way_and_scaled():
    (act,) = translate_sequence([{"action": "drag", "start_x": 1, "start_y": 2, "end_x": 3, "end_y": 4}])[0]
    out, _ = map_action_to_screen(act, shot_size=(100, 100), screen_size=(200, 200))
    assert [out[k] for k in ("from_x", "from_y", "to_x", "to_y")] == [2, 4, 6, 8]


# ── 说着话自己做的那几下 ──────────────────────────────────────────────────────


@pytest.fixture
def hand(monkeypatch):
    done = []

    async def act(action, params, _node):
        done.append((action, params))
        return {"success": True}

    monkeypatch.setattr(cul, "_default_act", act)
    monkeypatch.setattr(desktop_simple, "_see", _nothing_to_see)
    return done


async def _nothing_to_see(_eyes):
    return None


async def test_it_presses_what_he_said_even_without_the_shortcut_in_the_name(front, hand, asked):
    done = await desktop_simple.do("点", "保存")
    assert done.ok and hand == [("find_and_click", {"ref": "1.0", "name": "保存(S)"})]


async def test_it_types_into_the_only_box_and_scrolls_the_window_in_front(front, hand):
    assert (await desktop_simple.do("输入", "", "你好")).ok and (await desktop_simple.do("翻页", "下")).ok
    assert hand == [
        ("find_and_type", {"ref": "1.1", "name": "标题", "text": "你好"}),
        ("scroll", {"clicks": -5, "x": 200, "y": 150}),
    ]


async def test_when_it_is_not_sure_it_does_nothing_and_says_why(front, hand, asked):
    assert "没找到" in (await desktop_simple.do("点", "导出")).words
    front.graph = lambda read: window(read, [node("x", "button", "保存", 200, 20)])
    assert "2 个" in (await desktop_simple.do("点", "保存")).words
    assert "好几行" in (await desktop_simple.do("输入", "标题", "一行\n两行")).words
    front.graph = None
    assert "读不出" in (await desktop_simple.do("点", "保存")).words
    assert not hand


async def test_a_no_is_a_no(front, hand, asked):
    done = await desktop_simple.do("点", "删除")
    assert done.refused and not hand and asked.what
    asked.yes = True
    assert (await desktop_simple.do("点", "删除")).ok and len(hand) == 1


async def test_a_press_that_changed_nothing_is_not_called_done(front, hand, monkeypatch):
    async def same(_eyes):
        return Image.new("L", (100, 100))

    monkeypatch.setattr(desktop_simple, "_see", same)
    monkeypatch.setattr("core.perception.screen_now.ScreenNow.settle", lambda self: _nothing_to_see(self))
    pressed, turned = await desktop_simple.do("点", "保存"), await desktop_simple.do("翻页", "下")
    assert not pressed.ok and "没有变化" in pressed.words
    assert turned.ok and "到头" in turned.words


def test_which_buttons_are_asked_about():
    risky = ["删除", "Delete", "清空回收站", "Empty Recycle Bin", "发送", "Send", "Pay now", "卸载", "Shut down"]
    plain = ["保存", "Save", "还原", "Restore", "格式(O)", "Clear formatting", "清除格式", "Posts", "打开", ""]
    assert all(pressing(n) for n in risky) and not any(pressing(n) for n in plain)
