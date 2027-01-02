"""不让模型当裁判:对着原文把话逐条对过,说得出依据的才算数(``core/grounds.py``)。

docs/GROUNDED_AGENT_DESIGN.md §8。模型说的「原文里有」由代码去找;找不到、或者改出了原文里没有的数,那一条作废。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core.agent_team import AgentTeam, TeamMember, TeamStrategy
from core.grounds import against, as_text, compare, lines_of, read_points, read_remarks

FOUND = "合计 2580 元。餐饮 1260,交通 340,购物 980。"


def _points(rows, draft="这个月花了 2850 元。", originals=FOUND):
    return read_points(json.dumps(rows, ensure_ascii=False), lines=lines_of(draft), originals=originals)


def test_a_mismatch_needs_words_that_are_really_there():
    good = {"n": 1, "basis": "合计 2580 元", "same": False, "fix": "1. 这个月花了 2580 元。"}
    (point,) = _points([good])
    assert point.fix == "这个月花了 2580 元。" and "合计 2580 元" in as_text([point])
    assert _points([{**good, "basis": "合计 9999 元"}]) == [], "原文里没有这一截"
    assert _points([{**good, "fix": "这个月花了 3000 元。"}]) == [], "改出了原文里没有的数"
    assert _points([{**good, "n": 7}]) == []


@pytest.mark.parametrize(
    "sentence, fix, corrected",
    [
        ("我猜图书馆周一闭馆。", "图书馆周一闭馆整理。", False),  # 只多了两个字,没说错
        ("图书馆周一开门。", "图书馆周一不开门。", True),
        ("图书馆周二闭馆。", "图书馆周一闭馆。", True),
    ],
)
def test_saying_the_same_with_a_few_more_words_is_no_correction(sentence, fix, corrected):
    source = "周一闭馆整理"

    async def model(_system, _content):
        return json.dumps({"basis": source, "relation": "冲突", "fix": fix}, ensure_ascii=False)

    point, where = asyncio.run(against(model, sentence, [("官网", source)]))
    assert bool(point.fix) is corrected and bool(where) is corrected


def test_a_number_written_another_way_is_still_that_number():
    """实测里改对了却被丢掉的那一题:原文 12000 人,改成「12 千人」。"""
    source = "今年马拉松吸引 12,000 人报名,版本 4.5.1。"
    for fix, known in (("今年有 12 千人报名。", True), ("今年有 1.2 万人报名。", True), ("今年有 12 人报名。", False)):

        async def model(_system, _content, fix=fix):
            return json.dumps({"basis": "12,000 人报名", "relation": "冲突", "fix": fix}, ensure_ascii=False)

        point, _ = asyncio.run(against(model, "今年马拉松有 8 千人报名。", [("官网", source)]))
        assert bool(point.fix) is known, fix


def test_written_out_answers_count_the_same():
    """模型把 false 写成字符串、把两截数组分开回,都认得。"""
    rows = [{"n": 1, "basis": "合计 2580 元", "same": "false", "fix": "这个月花了 2580 元。"}]
    raw = f"{json.dumps(rows)}\n然后:[{json.dumps({'n': 0, 'need': '把票据找齐'})}]"
    points = read_points(raw, lines=lines_of("这个月花了 2850 元。"), originals=FOUND)
    assert points[0].fix and points[1].need == "把票据找齐"


def test_a_number_from_nowhere_is_asked_about():
    (point,) = _points([{"n": 1, "basis": "", "same": False, "fix": ""}])
    assert "2850" in point.need and "哪来的" in point.need


@pytest.mark.parametrize("basis, kept", [("合计 2580 元", 0), ("", 1)])
def test_when_every_line_stands_nothing_more_is_asked(basis, kept):
    async def ask(_system, _paper):
        return json.dumps([{"n": 1, "basis": basis, "same": True, "fix": ""}, {"n": 0, "need": "再详细一点"}])

    points = asyncio.run(compare(ask, "花了多少", "这个月花了 2580 元。", FOUND))
    assert sum(bool(p.need) for p in points) == kept


def test_a_remark_without_a_reason_or_on_words_nobody_wrote_is_dropped():
    draft = "def 平均(xs): return sum(xs)/len(xs)"
    rows = [
        {"says": "sum(xs)/len(xs)", "basis": "", "why": "xs 是空的时候会除以 0", "need": "先判断是不是空的"},
        {"says": "sum(xs)/len(xs)", "basis": "", "why": "", "need": "写得更好一点"},
        {"says": "根本没写过这句", "basis": "", "why": "不对", "need": "改"},
        {"says": "", "basis": "要支持负数", "why": "漏了", "need": "补上"},
    ]
    rows = [{"same": False, **r} for r in rows] + [{**rows[0], "same": True}]
    kept = read_remarks(json.dumps(rows, ensure_ascii=False), draft=draft, originals="写个求平均的函数,空列表返回 0")
    assert len(kept) == 1 and "除以 0" in kept[0]


# ── 一个写、一个对着原文看 ──────────────────────────────────────────────


class _Pair:
    """写的和看的。看的按剧本回,写的每次交一版。"""

    providers: dict = {}

    def __init__(self, *remarks):
        self.remarks, self.seen = list(remarks), []

    async def chat(self, messages, **_kw):
        system, user = messages[0]["content"], messages[-1]["content"]
        self.seen.append((system, user))
        said = json.dumps(self.remarks.pop(0), ensure_ascii=False) if "不说通过不通过" in system else "3 点在二楼开会。"
        return SimpleNamespace(
            content=said, tool_calls=None, input_tokens=1, output_tokens=1, provider="p", model="m", latency_ms=1
        )


def _run(router, task="把通知写出来:下午 4 点,二楼"):
    members = [
        TeamMember(agent_id=r, agent_name=n, provider="p", model=r, role_in_team=r)
        for r, n in (("executor", "写的"), ("critic", "看的"))
    ]
    return asyncio.run(AgentTeam("t", TeamStrategy.CRITIC, members, None, router).execute(task))


REMARK = {"same": False, "says": "3 点在二楼开会", "basis": "下午 4 点", "why": "时间不一样", "need": "改成 4 点"}


def test_nothing_to_point_out_means_done_in_one_round():
    router = _Pair([])
    assert _run(router).synthesized == "3 点在二楼开会。" and len(router.seen) == 2


def test_what_was_pointed_out_goes_back_with_its_basis(monkeypatch):
    monkeypatch.setenv("GALAXY_CRITIC_MAX_ROUNDS", "2")
    router = _Pair([REMARK], [])
    result = _run(router)
    again = router.seen[2][1]
    assert "依据:「下午 4 点」" in again and "不对的不用改" in again
    assert "还没弄清" not in result.synthesized


def test_what_they_could_not_settle_is_told_not_hidden(monkeypatch):
    monkeypatch.setenv("GALAXY_CRITIC_MAX_ROUNDS", "2")
    result = _run(_Pair([REMARK], [REMARK]))
    assert "还没弄清" in result.synthesized and "时间不一样" in result.synthesized
