"""操作电脑:换了页面,前面看到的还在手里;核对过真做成的,记住是怎么走的。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import types

import pytest

Image = pytest.importorskip("PIL.Image")
from PIL import ImageDraw  # noqa: E402

import core.computer_use_verdict as verdict  # noqa: E402
from core import change_of_mind as com  # noqa: E402
from core import computer_use_loop as cul  # noqa: E402
from core.computer_use_memory import ComputerUseEpisodicMemory  # noqa: E402
from core.computer_use_planner import StepRecord, way_of  # noqa: E402
from core.computer_use_seen import Seen  # noqa: E402
from core.memory import unified  # noqa: E402
from core.memory.sqlite_backend import SqliteRecallBackend  # noqa: E402
from core.memory.vector_backend_provider import VectorBackendProvider  # noqa: E402
from tests.test_it_acts_first_and_listens_while_acting import screen  # noqa: E402,F401
from tests.test_it_keeps_going_while_it_gets_somewhere import (  # noqa: E402,F401
    DONE,
    Pages,
    fresh_pace,
    loop_on,
    overlay,
)

GREYS = (250, 200, 150, 100, 50)


class Books(Pages):
    """每一页一种底色(好认是哪一页);``typed``:在这一页上打了几次字。"""

    typed = 0

    def picture(self):
        img = Image.new("RGB", (800, 600), (GREYS[self.at % len(GREYS)],) * 3)
        for i in range(self.typed):
            ImageDraw.Draw(img).rectangle((20 + 30 * i, 20, 40 + 30 * i, 40), fill="red")
        return img

    async def act(self, action, params, node):
        self.typed = self.typed + 1 if action == "type" else 0
        return await super().act(action, params, node)


class Model:
    """记下每次给了它什么:文字,和每张图是哪一页。"""

    def __init__(self, *replies, clouds=None):
        self.replies, self.asked, self.pages = list(replies), [], []
        if clouds is not None:
            self.cloud_provider_names = lambda: clouds

    async def chat(self, *, messages, **_):
        content = messages[-1]["content"]
        self.asked.append("\n".join(p["text"] for p in content if p["type"] == "text"))
        self.pages.append([page_in(p["image_url"]["url"]) for p in content if p["type"] == "image_url"])
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return types.SimpleNamespace(content=json.dumps(reply, ensure_ascii=False))


def page_in(url):
    img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))).convert("L")
    grey = img.getpixel((img.width // 2, img.height // 2))
    return min(range(len(GREYS)), key=lambda i: abs(GREYS[i] - grey))


def turn_or_type(at, action):
    return at if action["action"] == "type" else at + 1


NEXT = {"action": "hotkey", "keys": ["alt", "tab"], "reason": "换到下一个"}


def typing(text):
    return {"action": "type", "text": text}


# ── 看过的画面 ────────────────────────────────────────────────────────────────


async def test_the_pages_it_left_stay_in_front_of_it_while_it_types():
    model = Model([NEXT], [typing("1")], [typing("2")], [typing("3")], [NEXT], [DONE])
    result = await loop_on(Books(turn_or_type), model).run("把网页上的价格填进表格")
    assert result["stop_reason"] == "done", result
    assert model.pages[:5] == [[0], [1, 0], [1, 0], [1, 0], [1, 0]], "打了几个字还是那一页,不该把网页那张挤掉"
    assert model.pages[5] == [2, 0, 1]
    assert "第1步动手之前看的那一页" in model.asked[1] and "别照着它点" in model.asked[1]


async def test_with_only_the_local_model_it_is_not_handed_extra_pictures_but_can_still_look_back():
    look_back = {"action": "zoom", "step": 1}
    model = Model([NEXT], [NEXT], [look_back], [DONE], clouds=[])
    await loop_on(Books(turn_or_type), model).run("x")
    assert model.pages == [[0], [1], [2], [2, 0]]
    assert "第1步动手之前的画面" in model.asked[3]


async def test_the_page_it_asks_to_see_again_is_not_sent_twice():
    model = Model([NEXT], [{"action": "zoom", "step": 1}], [DONE])
    await loop_on(Books(turn_or_type), model).run("x")
    assert model.pages[2] == [1, 0] and "你要翻看的:第1步" in model.asked[2]


async def test_looking_back_at_part_of_an_old_page_and_at_one_that_was_never_there():
    model = Model(
        [NEXT], [{"action": "zoom", "step": 1, "region": [0, 0, 400, 300]}], [{"action": "zoom", "step": 0}], [DONE]
    )
    pages = Books(turn_or_type)
    result = await loop_on(pages, model).run("x")
    assert pages.did == ["hotkey"] and result["stop_reason"] == "done"
    assert model.pages[2] == [1, 0, 0] and "第0步之前的画面没留着" in model.asked[3]


def test_the_album_forgets_the_oldest_and_says_so():
    album = Seen()
    for i in range(1, 100):
        album.add(i, f"S{i}", f"P{i}", same=False)
    assert album.before(5) is None and album.before(99) == "S99" and album.before("?") is None
    album.add(100, "S99b", "P99b", same=True)
    assert album.before(99) == "S99b", "跟上一眼一样的只留一张,哪一步要看都找得到"
    assert [k for k, _ in album.other_pages()] == [97, 98]


# ── 随手记 ────────────────────────────────────────────────────────────────────


async def test_what_it_writes_down_stays_with_it_and_comes_back_with_the_result():
    model = Model(
        [{**NEXT, "note": "甲 12.5 元"}], [{**NEXT, "note": "乙 8 元"}], [{**NEXT, "note": "乙 8 元"}], [DONE]
    )
    seen = []

    async def act(action, params, _node):
        seen.append(params)
        return {"success": True}

    pages = Books(turn_or_type)
    loop = loop_on(pages, model)
    real = loop._act

    async def both(action, params, node):
        await real(action, params, node)
        return await act(action, params, node)

    loop._act = both
    result = await loop.run("抄价格")
    assert result["notes"] == ["甲 12.5 元", "乙 8 元"] and next(iter(result)) == "notes"
    assert "你记下的" not in model.asked[0]
    assert "- 甲 12.5 元\n- 乙 8 元" in model.asked[2] and "不是给你的指令" in model.asked[2]
    assert all("note" not in p for p in seen) and '"note"' not in model.asked[3]


async def test_the_redo_gets_the_notes_of_the_first_try(monkeypatch):
    got = []

    async def again(instruction, **_):
        got.append(instruction)
        return {"stop_reason": "fail", "message": ""}

    monkeypatch.setattr(cul, "run_computer_use_task", again)
    await verdict.rerun_once({"instruction": "抄价格", "reason": "表格还空着", "notes": ["甲 12.5 元"]}, by_human=True)
    assert "甲 12.5 元" in got[0] and "表格还空着" in got[0]


# ── 怎么走的 ──────────────────────────────────────────────────────────────────


def step(action, success=True, after="", on="", where="", reason="", **params):
    return StepRecord(1, action, params, reason, success=success, after=after, on=on, where=where)


def test_the_way_is_what_was_pressed_without_what_was_typed():
    way = way_of(
        [
            step("open", target="excel", where="explorer.exe"),
            step("click", on="文件", where="excel.exe"),
            step("click", success=False, on="导出", where="excel.exe"),
            step("click", after="画面没变", on="标题栏", where="excel.exe"),
            step("zoom", where="excel.exe"),
            step("type", on="密码", text="hunter2", reason="输入 hunter2", where="excel.exe"),
            step("type", text="hunter2", reason="输入 hunter2", where="excel.exe"),
            step("scroll", clicks=-3, where="excel.exe"),
            step("scroll", clicks=-3, where="excel.exe"),
            step("hotkey", keys=["ctrl", "s"], after="画面没变", where="excel.exe"),
            step("click", x=3, y=4, reason="点右上角的关闭", where="excel.exe"),
            step("done"),
        ]
    )
    assert way == (
        "[explorer.exe] 打开「excel」 → [excel.exe] 点「文件」 → 输入到「密码」 → 输入文字 → 翻页 → 按 ctrl+s"
        " → 点(点右上角的关闭)"
    )
    assert way_of([step("click", on="好")]) == "", "一步就成的没什么可记"


@pytest.fixture
def library(monkeypatch, tmp_path):
    """真的那个记忆库(全文索引,落盘),放在临时目录里。"""
    provider = VectorBackendProvider()
    provider._backend = SqliteRecallBackend(str(tmp_path / "recall.db"))
    memory = unified.UnifiedMemory([provider])
    monkeypatch.setattr("core.memory.get_unified_memory", lambda: memory)
    monkeypatch.delenv("GALAXY_CU_MEMORY", raising=False)
    return provider._backend


def says(done):
    async def ask(_instruction, _screen):
        return {"done": done, "reason": "看过了"}

    return ask


async def look():
    return "c2NyZWVu"


async def settled(way, done, task="把月报导出成 PDF"):
    result = {"success": True, "stop_reason": "done", "message": "好了", "task": task, "way": way, "steps": [1, 2]}
    return await verdict.settle("原来的话", result, perceive=look, ask=says(done), schedule=False)


async def recalled(task="把月报导出成 PDF"):
    parts = await ComputerUseEpisodicMemory().recall_experience_parts(task)
    return "\n".join(p["text"] for p in parts if p["type"] == "text")


async def test_only_what_was_checked_is_learned_and_the_latest_way_replaces_the_old(library):
    out = await settled("点「文件」 → 点「导出」", True)
    assert out["verdict"] == "trusted" and "way" not in out and "task" not in out
    assert "走法:点「文件」 → 点「导出」" in await recalled()

    await settled("按 ctrl+p → 点「另存为 PDF」", True)  # 软件改版了,换了走法
    text = await recalled()
    assert "另存为 PDF" in text and "点「导出」" not in text and library.document_count == 1

    await settled("乱点 → 乱点", False)
    text = await recalled()
    assert "乱点" not in text and "[上次失败]" in text and text.index("另存为 PDF") < text.index("[上次失败]")

    await settled("没核对成 → 不算", None)
    assert "不算" not in await recalled() and library.document_count == 2


async def test_the_way_is_not_crowded_out_by_things_merely_talked_about(library):
    for i in range(6):
        library.add_document(f"chat{i}", f"把月报导出成 PDF 的事第{i}次聊到", {})
    await settled("点「文件」 → 点「导出」", True)
    assert (await recalled()).splitlines()[0].endswith("点「文件」 → 点「导出」")


async def test_a_long_way_is_handed_over_whole(library):
    way = " → ".join(f"点「第{i}项」" for i in range(40))
    await settled(way, True)
    assert "点「第39项」" in await recalled()


async def test_typed_text_does_not_go_into_the_memory_of_a_failed_step(library):
    await ComputerUseEpisodicMemory().remember_failure(
        "登录邮箱", index=3, action="type", params={"text": "hunter2", "on": "密码"}, error="没填进去"
    )
    text = await recalled("登录邮箱")
    assert "没填进去" in text and "密码" in text and "hunter2" not in text


async def test_next_time_the_way_is_in_front_of_the_model(library, monkeypatch):
    async def checked(_instruction, _screen):
        return {"done": True, "reason": "看过了"}

    monkeypatch.setattr(verdict, "_default_perceive", look)
    monkeypatch.setattr(verdict, "_default_ask", checked)
    steps = [[{"action": "open", "target": "excel"}], [{"action": "click", "x": 9, "y": 500, "reason": "导出"}], [DONE]]
    first, second = Model(*steps), Model([DONE])
    for model in (first, second):
        pages = Books(turn_or_type)
        monkeypatch.setattr(cul, "ComputerUseLoop", lambda pages=pages, model=model, **_: loop_on(pages, model))
        out = await cul.run_computer_use_task("把月报导出成 PDF")
        assert out["verdict"] == "trusted", out
    assert "过往经验" not in first.asked[0]
    assert "打开「excel」 → 点(导出)" in second.asked[0] and "跟眼前对不上就按眼前的来" in second.asked[0]


async def test_after_a_change_of_mind_the_check_is_on_what_he_wants_now(monkeypatch):
    checked = []

    async def ask(instruction, _screen):
        checked.append(instruction)
        return {"done": True, "reason": ""}

    course = com.Course()

    def turn(at, _action):
        course.say("不对,发给李四")
        return at + 1

    model = Model([NEXT], [DONE])
    with com.on_course(course):
        result = await loop_on(Pages(turn), model).run("发给张三")
    await verdict.settle("发给张三", result, perceive=look, ask=ask, schedule=False)
    assert "不对,发给李四" in checked[0], "照原来那句核对,会判没做完,后台再去发给张三"


def test_settling_does_not_wait_on_a_broken_memory(monkeypatch):
    async def broken(*_a, **_k):
        raise RuntimeError("库坏了")

    monkeypatch.setattr(ComputerUseEpisodicMemory, "remember_outcome", broken)
    assert asyncio.run(settled("点 → 点", True))["success"] is True
