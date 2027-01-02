"""操作电脑:几个动作排好时间一起做。真窗口上的那几条在 test_hands_on_a_real_window.py。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types

import pytest

from core import approval_gate
from core import computer_use_loop as cul
from core import desktop_automation as da
from core import desktop_timed
from core.change_of_mind import Course, on_course
from core.computer_use_dialects import map_action_to_screen
from core.computer_use_planner import _planner_system, pressed_on_the_way
from core.desktop_timed import lay_out, play, wrong_with
from core.schemas.ui_element import UIBounds, UIElementNode, UIGraph


class Hands:
    """记下每一下和时间;最前面是哪个窗口由测试说。"""

    def __init__(self) -> None:
        self.did, self.window, self.under, self.began = [], 1, 1, time.monotonic()
        self.on_edge = lambda *_: None

    def codes(self, key):
        known = {"w": [87], "W": [16, 87], "E": [16, 69], "shift": [16], "ctrl": [17], "c": [67], "enter": [13]}
        if key not in known:
            raise ValueError(f"认不出的按键:{key}")
        return known[key]

    def _note(self, *what):
        self.did.append((*what, round((time.monotonic() - self.began) * 1000)))

    def edge(self, what, one, down):
        self._note(what, one, down)
        self.on_edge(what, one, down)

    def point_at(self, x, y):
        self._note("to", x, y)

    def nudge(self, dx, dy):
        self._note("by", dx, dy)

    def wheel(self, n):
        self._note("wheel", n)

    def front(self):
        return self.window

    def under_pointer(self):
        return self.under

    def still_down(self):
        down = set()
        for what, one, *rest in self.did:
            if what in ("key", "button"):
                (down.add if rest[0] else down.discard)((what, one))
        return down


def run(moves, hands=None, stop=None):
    hands = hands or Hands()
    hands.began = time.monotonic()
    return play(lay_out(moves), hands, stop or threading.Event(), hands.window), hands


# ── 表 ──────────────────────────────────────────────────────────────────────


def test_things_overlap_and_end_when_they_were_told_to():
    why, hands = run([{"at": 0, "for": 300, "key": "w"}, {"at": 100, "for": 100, "turn": [40, -7]}])
    assert why == "" and not hands.still_down()
    down, up = hands.did[0], hands.did[-1]
    assert down[:3] == ("key", 87, True) and up[:3] == ("key", 87, False) and 290 <= up[3] - down[3] <= 450
    turned = [d for d in hands.did if d[0] == "by"]
    assert (sum(d[1] for d in turned), sum(d[2] for d in turned)) == (40, -7) and len(turned) > 5


def test_a_path_goes_through_every_corner_with_the_button_down():
    beats = lay_out([{"for": 200, "path": [[0, 0], [100, 0], [100, 50]], "button": "left"}])
    went = [b.arg for b in beats if b.what == "to"]
    assert went[0] == (0, 0) and went[-1] == (100, 50) and any(x == 100 and y < 10 for x, y in went)
    presses = [b for b in beats if b.what == "button"]
    last = max(b.at for b in beats if b.what == "to")
    assert presses[0].at < beats[2].at and presses[1].at > last  # 到了头还停一下才松


def test_the_same_key_twice_in_a_row_is_two_presses():
    _, hands = run([{"at": 0, "for": 50, "key": "w"}, {"at": 50, "for": 50, "key": "w"}])
    assert [d[2] for d in hands.did] == [True, False, True, False]


def test_a_shared_shift_stays_down_until_the_last_one_is_done():
    _, hands = run([{"at": 0, "for": 60, "key": "W"}, {"at": 30, "for": 90, "key": "E"}])
    assert [d[2] for d in hands.did if d[1] == 16] == [True, False]
    assert hands.did[-2][1] in (16, 69) and hands.did[-1][1] in (16, 69)


@pytest.mark.parametrize(
    "moves, said",
    [
        ([], "moves"),
        (None, "moves"),
        (["w"], "第 1 条"),
        ([{"key": "w"}, {"at": -1, "key": "w"}], "第 2 条"),
        ([{"at": "0", "key": "w"}], '"at"'),
        ([{"key": "w", "click": [1, 1]}], "一样"),
        ([{"at": 5}], "一样"),
        ([{"key": ""}], "按键"),
        ([{"click": [1]}], "[x, y]"),
        ([{"path": [[1, 1]]}], "两个点"),
        ([{"scroll": "3"}], "整数"),
        ([{"button": "x"}], "没有「x」键"),
        ([{"click": [1, 1], "for": 200}, {"at": 100, "click": [5, 5]}], "只有一只"),
        ([{"at": 20000, "for": 20000, "key": "w"}], "30 秒"),
    ],
)
def test_what_is_written_wrong_is_said_before_anything_is_done(moves, said):
    assert said in wrong_with(moves)


def test_an_unknown_key_means_nothing_was_done():
    why, hands = run([{"key": "w"}, {"key": "ctrl+nope"}])
    assert "nope" in why and not hands.did


# ── 停 ──────────────────────────────────────────────────────────────────────


def test_another_window_in_front_ends_it_and_everything_is_let_go():
    hands = Hands()
    threading.Timer(0.1, lambda: setattr(hands, "window", 2)).start()
    began = time.monotonic()
    why, _ = run([{"for": 5000, "key": "w"}, {"for": 5000, "button": "right"}, {"at": 4000, "key": "enter"}], hands)
    assert "换了别的窗口" in why and time.monotonic() - began < 1
    assert not hands.still_down() and not any(d[1] == 13 for d in hands.did)


def test_the_window_it_clicked_on_may_come_to_the_front():
    hands = Hands()
    hands.under = 2
    hands.on_edge = lambda what, _one, down: what == "button" and down and setattr(hands, "window", 2)
    why, _ = run([{"click": [5, 5]}, {"at": 300, "key": "w"}], hands)
    assert why == "" and any(d[1] == 87 for d in hands.did)


def test_the_last_click_may_open_another_window():
    hands = Hands()
    hands.on_edge = lambda what, _one, down: down and setattr(hands, "window", 9)
    assert run([{"click": [5, 5]}], hands)[0] == "" and not hands.still_down()


def test_what_the_system_would_not_take_is_said_and_the_rest_let_go():
    hands = Hands()
    hands.nudge = lambda *_: (_ for _ in ()).throw(OSError("不收"))
    why, _ = run([{"for": 500, "key": "w"}, {"at": 50, "turn": [1, 1]}], hands)
    assert "不收" in why and not hands.still_down()


# ── 接在整体里 ────────────────────────────────────────────────────────────────


@pytest.fixture()
def hands(monkeypatch):
    """这台机器上的那双手换成记账的;其余(仲裁器、挑后端、问人那道门)都是真的。"""
    from core import windows_execution_arbiter as wea

    hands = Hands()
    monkeypatch.setattr(desktop_timed, "_thread", None)
    backend = da.Backend("timed_hands", da.LEVEL_GUI, "", lambda: (desktop_timed.runner(hands, lambda: None), ""))
    level = da.level_executor(da.LEVEL_GUI, backends=(backend,), record=da.TrackRecord("/nonexistent/x.json"))
    arbiter = wea.WindowsExecutionArbiter(gui_executor=level)
    monkeypatch.setattr(wea, "get_windows_arbiter", lambda: arbiter)
    monkeypatch.setenv("GALAXY_CU_MEMORY", "0")
    monkeypatch.setenv("GALAXY_CU_SETTLE_S", "0")
    return hands


@pytest.fixture()
def gate(monkeypatch):
    asked, answer = [], [True]

    async def nod(node, action, params):
        if action != "get_screen_size":
            asked.append((node, action))
        return approval_gate.NodeGateVerdict(answer[0], "" if answer[0] else "他没点头")

    monkeypatch.setattr(approval_gate, "gate_node_call", nod)
    return types.SimpleNamespace(asked=asked, answer=answer)


class Model:
    def __init__(self, *replies):
        self.replies, self.asked = list(replies), []

    async def chat(self, *, messages, **_):
        self.asked.append(messages[-1]["content"][0]["text"])
        return types.SimpleNamespace(content=json.dumps(self.replies[min(len(self.asked), len(self.replies)) - 1]))


def loop_with(model):
    pictures = iter(range(10_000))

    async def screen():
        return f"picture-{next(pictures)}"

    return cul.ComputerUseLoop(router=model, perceive_fn=screen)


DONE = [{"action": "done", "result": "好了"}]


def test_the_whole_way_down_to_the_hands(hands, gate):
    model = Model([{"action": "together", "moves": [{"for": 200, "key": "w"}, {"at": 50, "scroll": -2}]}], DONE)
    result = asyncio.run(loop_with(model).run("往前走"))
    assert result["success"], result
    assert [d[:3] for d in hands.did if d[0] == "key"] == [("key", 87, True), ("key", 87, False)]
    assert any(d[:2] == ("wheel", -2) for d in hands.did)
    assert gate.asked == [(da.DESKTOP_NODE, "together")]


def test_without_his_nod_nothing_moves(hands, gate):
    gate.answer[0] = False
    model = Model([{"action": "together", "moves": [{"key": "w"}]}], [{"action": "fail", "result": "x"}])
    asyncio.run(loop_with(model).run("往前走"))
    assert not hands.did and "他没点头" in model.asked[1]


def test_a_table_written_wrong_goes_back_to_the_model_with_the_reason(hands, gate):
    model = Model([{"action": "together", "moves": [{"key": "w"}, {"at": 9}]}], DONE)
    asyncio.run(loop_with(model).run("往前走"))
    assert not hands.did and not gate.asked and "第 2 条" in model.asked[1]


def test_he_says_something_else_and_it_lets_go_at_once(hands, gate):
    model = Model([{"action": "together", "moves": [{"for": 20000, "key": "w"}]}], DONE)
    course = Course()

    async def both():
        with on_course(course):
            job = asyncio.ensure_future(loop_with(model).run("往前走"))
            while not hands.did:
                await asyncio.sleep(0.01)
            course.say("别走了")
            return await asyncio.wait_for(job, 5)

    result = asyncio.run(both())
    time.sleep(0.1)
    assert not hands.still_down() and "别走了" in model.asked[1]
    assert "做到一半停下了" in result["steps"][0]["error"]


def test_being_stopped_lets_go_too(hands, gate):
    model = Model([{"action": "together", "moves": [{"for": 20000, "key": "w"}]}])

    async def stopped():
        job = asyncio.ensure_future(loop_with(model).run("往前走"))
        while not hands.did:
            await asyncio.sleep(0.01)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job

    asyncio.run(stopped())
    time.sleep(0.1)
    assert not hands.still_down()


def test_the_window_that_came_up_while_asking_him_gets_nothing(hands, monkeypatch):
    async def he_clicks_the_panel(*_a):
        hands.window = 7
        return approval_gate.NodeGateVerdict(True)

    monkeypatch.setattr(approval_gate, "gate_node_call", he_clicks_the_panel)
    out = asyncio.run(cul._act_on_this_desktop("together", {"moves": [{"key": "enter"}]}))
    assert not out["success"] and not hands.did


def _front():
    button = UIElementNode(node_id="1", role="button", label="删除", bounds=UIBounds(x=100, y=100, width=80, height=30))
    return UIGraph(root=UIElementNode(role="window", label="相册", children=[button]))


@pytest.mark.parametrize(
    "moves",
    [
        [{"key": "ctrl"}, {"at": 100, "click": [120, 110]}],
        [{"click": ["120", "110"]}],
        [{"path": [[0, 0], [120, 110]]}, {"at": 200, "button": "left"}],  # 移过去再按
    ],
)
def test_a_button_that_cannot_be_undone_is_asked_about_here_as_well(hands, gate, monkeypatch, moves):
    asked = []

    async def no(name, window):
        asked.append((name, window))
        return "他没点头"

    monkeypatch.setattr(cul, "may_press", no)
    model = Model([{"action": "together", "moves": moves}], [{"action": "fail", "result": "x"}])
    loop = loop_with(model)
    loop._front = _front()
    asyncio.run(loop.run("整理相册"))
    assert asked == [("删除", "相册")] and not hands.did
    assert pressed_on_the_way("together", {"moves": moves}, _front()) == ["删除"]


def test_places_are_turned_into_screen_places():
    said = {
        "action": "together",
        "moves": [{"click": [10, 20]}, {"at": 100, "path": [[1, 2], [3, 4]]}, {"turn": [10, 10]}, {"click": "坏的"}],
    }
    mapped, _ = map_action_to_screen(said, shot_size=(100, 100), screen_size=(200, 300))
    assert mapped["moves"][0]["click"] == [20, 60] and mapped["moves"][1]["path"] == [[2, 6], [6, 12]]
    assert mapped["moves"][2]["turn"] == [10, 10] and mapped["moves"][3]["click"] == "坏的"
    assert said["moves"][0]["click"] == [10, 20], "模型自己说的那份不动"


def test_only_where_it_can_be_done_is_the_model_told(monkeypatch):
    from core import system_api

    monkeypatch.setattr(system_api, "get_system_api", lambda: types.SimpleNamespace(is_available=True))
    assert "together" in _planner_system(da.DESKTOP_NODE) and "together" not in _planner_system("Node_33_ADB")
    monkeypatch.setattr(system_api, "get_system_api", lambda: types.SimpleNamespace(is_available=False))
    assert "together" not in _planner_system(da.DESKTOP_NODE)
