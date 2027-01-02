"""阈限态里几条路子各推演一遍:都摆出来,不排名次、不替做事的模型挑(docs/GROUNDED_AGENT_DESIGN.md §8)。

模拟器说「成功」不是证据。以前按「模拟成没成、步数多少」选出一条当剧本照着做;现在每条路子各带一份账
(真跑过的、只是模拟的、还缺的)一起交给做事的模型,走哪条它自己定。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core import liminal_rehearsal
from core.liminal_rehearsal import CandidatePlan, LiminalRehearsal, RehearsalOutcome, handed_over, n_candidates


def _step(tool, simulated=True):
    return {"tool": tool, "args": {}, "result": {"ok": 1}, "simulated": simulated}


def test_both_ways_are_handed_over_with_what_is_real_and_what_is_missing():
    a = CandidatePlan("快", "直接写", RehearsalOutcome([_step("write")], ["不知道写到哪"]))
    b = CandidatePlan("稳", "先看再写", RehearsalOutcome([_step("read", simulated=False), _step("write")]))
    text = handed_over([a, b])
    assert "【快】" in text and "【稳】" in text and "你看着事实定" in text
    assert (
        "不知道写到哪" in text and "真跑过的" in text.split("【稳】")[1] and "真跑过的" not in text.split("【稳】")[0]
    )


def test_nothing_came_out_means_nothing_is_said():
    assert handed_over([CandidatePlan("直接", "", RehearsalOutcome())]) == ""


def test_n_candidates_env(monkeypatch):
    monkeypatch.delenv("GALAXY_REHEARSAL_CANDIDATES", raising=False)
    # 默认 2 而不是 1。改默认的理由不是"多点更好"：candidate_paths
    # 只在多候选分支里产出，默认 1 时阈限态的可视内容整条链路失效——那等于接了一根
    # 没有信号的线。2 是"能看见权衡"的最小值：有两条候选才谈得上"在评估多个"。
    assert n_candidates() == 2, "默认多候选，否则阈限态的可视内容无从产出"
    monkeypatch.setenv("GALAXY_REHEARSAL_CANDIDATES", "1")
    assert n_candidates() == 1, "显式设 1 可退回单方案"
    monkeypatch.setenv("GALAXY_REHEARSAL_CANDIDATES", "3")
    assert n_candidates() == 3
    monkeypatch.setenv("GALAXY_REHEARSAL_CANDIDATES", "99")
    assert n_candidates() == 5, "上限封顶 5"
    monkeypatch.setenv("GALAXY_REHEARSAL_CANDIDATES", "x")
    assert n_candidates() == 2, "非法值回落到默认值"


# ── rehearse_options 端到端(假路由)────────────────────────────────────────
class _Resp:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _FakeRouter:
    """按 prompt 内容路由:候选生成→JSON数组;模拟器→response。
    chat_with_tools 首轮给一个只读工具调用,次轮收手 → 每候选一步轨迹。"""

    def __init__(self, n_approaches=3):
        self._n = n_approaches

    async def chat(self, messages, temperature=0.0, max_tokens=0):
        prompt = messages[-1]["content"]
        if "种" in prompt and "策略" in prompt:
            arr = [{"label": f"方案{i+1}", "approach": f"策略{i+1}"} for i in range(self._n)]
            import json as _j

            return _Resp(content=_j.dumps(arr, ensure_ascii=False))
        return _Resp(content='{"response": {"ok": true}, "state_delta": {}}')

    async def chat_with_tools(self, messages, tools=None, max_tokens=0):
        # 若本轮已经喂过工具结果(出现 role=tool),就收手表示完成。
        if any(m.get("role") == "tool" for m in messages):
            return _Resp(content="完成")
        return _Resp(
            content="",
            tool_calls=[{"id": "c1", "function": {"name": "node__fs__read_file", "arguments": '{"path":"/a"}'}}],
        )


@pytest.mark.asyncio
async def test_each_way_is_walked_once():
    r = LiminalRehearsal(_FakeRouter(n_approaches=3), real_dispatch=None, tools=_TOOLS)
    assert len(await r.rehearse_options("读取文件", candidates=1)) == 1
    plans = await r.rehearse_options("读取文件并处理", candidates=3)
    assert [p.label for p in plans] == ["方案1", "方案2", "方案3"]


@pytest.mark.asyncio
async def test_the_panel_sees_the_ways_but_no_winner(monkeypatch):
    shown = []
    monkeypatch.setattr(liminal_rehearsal, "should_rehearse", lambda *_a: True)
    monkeypatch.setattr(liminal_rehearsal, "_publish_summary", shown.append)
    monkeypatch.setattr("core.local_brain_policy.cloud_thinks", lambda _r: (True, ""))
    messages = []
    meta = await liminal_rehearsal.rehearse_first(
        "读取文件", messages, router=_FakeRouter(2), tools=_TOOLS, dispatch=None, complexity=0.9
    )
    assert shown[0]["candidate_paths"] == meta["rehearsal_candidates"] == ["方案1", "方案2"]
    assert shown[0]["committed_path"] is None and len(messages) == 1


@pytest.mark.asyncio
async def test_the_local_model_does_not_rehearse(monkeypatch):
    monkeypatch.setattr(liminal_rehearsal, "should_rehearse", lambda *_a: True)
    local = SimpleNamespace(providers={"ollama": SimpleNamespace(source_type="local_openai", base_url="")})
    messages = []
    assert await liminal_rehearsal.rehearse_first("x", messages, router=local, tools=_TOOLS, dispatch=None) == {}
    assert messages == []


_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "node__fs__read_file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        },
    },
]
