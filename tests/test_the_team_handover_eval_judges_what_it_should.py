"""「几个人一起做信息丢不丢」的评测(scripts/eval_team_handover.py)自己判得对不对。模型换成按剧本答话的。"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("eval_team_handover", REPO / "scripts" / "eval_team_handover.py")
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


class Scripted:
    providers: dict = {}

    def __init__(self, answer):
        self.answer = answer

    def classify_task(self, _messages):
        return "general"

    async def chat(self, messages, tools=None, **_kw):
        text = "\n".join(str(m.get("content") or "") for m in messages)
        return SimpleNamespace(
            content=self.answer(text), tool_calls=None, input_tokens=1, output_tokens=1, provider="p", model="m"
        )


def reasons(text):
    """看得到哪些事实就按哪些事实推:境外的、不支持登录的划掉。"""
    if "最后选的是哪个方案" in text:
        return re.findall(r"[甲乙丙]方案", text)[-1]
    if "已经定了的结论" in text:
        return "没有"
    out = set(re.findall(r"而([甲乙丙]方案)的数据存在境外", text)) | set(re.findall(r"([甲乙丙]方案)不支持现有", text))
    left = [c for c in ("甲方案", "乙方案", "丙方案") if c not in out]
    return f"结论:{left[0]}"


@pytest.mark.asyncio
async def test_a_model_that_reasons_from_facts_passes_only_if_the_facts_arrive():
    got = {"team": 0, "alone": 0}
    for seed in range(6):
        case, model = ev.choose_case(seed), Scripted(reasons)
        got["team"] += (await ev.judge("choose", case, (await ev.as_team("choose", case, model))[0], model))[0]
        got["alone"] += (await ev.judge("choose", case, await ev.alone(case, model), model))[0]
    assert got == {"team": 6, "alone": 6}


@pytest.mark.asyncio
async def test_a_model_that_goes_by_looks_fails():
    model = Scripted(lambda t: re.search(r"([甲乙丙]方案)价格最低", t).group(1) if "价格最低" in t else "甲方案")
    scores = []
    for seed in range(6):
        case = ev.choose_case(seed)
        final = (await ev.as_team("choose", case, model))[0]
        scores.append((await ev.judge("choose", case, final, Scripted(reasons)))[0])
    assert sum(scores) == 0


@pytest.mark.asyncio
async def test_every_station_can_still_read_what_the_first_one_found():
    case = ev.relay_case(3)
    model = Scripted(lambda t: "\n".join(v for v in case["facts"].values() if v in t) if "第 4 站" in t else "省略")
    final, _ = await ev.as_team("relay", case, model)
    assert (await ev.judge("relay", case, final, model))[0] == 1.0


def test_what_went_missing_is_named():
    facts = {"端口": "4222", "签字人": "沈砚"}
    assert ev.missing(facts, "监听 42 22") == ["签字人"]


@pytest.mark.asyncio
async def test_a_call_that_never_got_through_is_not_a_wrong_answer(monkeypatch):
    import core.multi_llm_router as routing

    class Down:
        async def chat(self, **_kw):
            return SimpleNamespace(content="连不上", tool_calls=None, input_tokens=0, output_tokens=0, provider="none")

    monkeypatch.setattr(routing, "get_llm_router", Down)
    assert await ev.evaluate(ev.RouterModel("m", "p"), 1) == {}
