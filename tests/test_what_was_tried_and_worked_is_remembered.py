"""只记证实过的教训:这一轮里没成、改了一处就成了的做法,看的是工具返回,不是模型自己说的。"""

from __future__ import annotations

import asyncio
import json

import pytest

from core import live_check
from core.live_check import ToolOutcome, tried_and_worked


def _o(ok, name="fs__write", **args):
    return ToolOutcome(name, ok, "" if ok else "没有权限", json.dumps(args))


@pytest.mark.parametrize(
    "outcomes, learned",
    [
        ([_o(False, path="/root/a.txt", text="hi"), _o(True, path="/home/a.txt", text="hi")], 1),
        ([_o(False, path="/root/a.txt", text="hi")], 0),  # 没试出来
        ([_o(False, path="/a", text="hi"), _o(True, path="/a", text="hi")], 0),  # 一样的再来一次就好了:碰巧
        ([_o(False, path="/root/a.txt", text="hi"), _o(True, "fs__read", path="/home/a.txt", text="hi")], 0),
        ([_o(False, q="北京天气"), _o(True, q="how to bake sourdough bread at home for beginners")], 0),  # 另一件事
    ],
)
def test_only_what_the_tools_confirmed(outcomes, learned):
    assert len(tried_and_worked(outcomes)) == learned


def test_it_goes_into_memory_without_secrets_and_comes_back_next_time(monkeypatch):
    kept = []

    class Memory:
        def remember(self, text, **_kw):
            kept.append(text)

    monkeypatch.setattr("core.memory.get_unified_memory", lambda: Memory())

    async def turn():
        token = live_check.open_turn()
        args = {"host": "nas", "password": "hunter2hunter2"}
        live_check.note_tool_outcome("nas__login", False, "端口不对", {**args, "port": 80})
        live_check.note_tool_outcome("nas__login", True, "", {**args, "port": 5000}, {"success": True})
        live_check.late_check({"response": "连上了。"}, session_id="s", source="chat", asked="连一下 NAS")
        live_check.close_turn(token)
        await asyncio.sleep(0.2)

    asyncio.run(turn())
    (line,) = kept
    assert "连一下 NAS" in line and "端口不对" in line and "5000" in line and "hunter2" not in line
