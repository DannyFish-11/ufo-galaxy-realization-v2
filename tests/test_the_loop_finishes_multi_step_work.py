"""主循环把一件多步的事做完,做不完也有一句交代。

真循环 + 照剧本回话的假模型。此前:
- 同一个工具连着用到第三次就被拦,不看参数 —— 打开应用、点、输入都是 devices__invoke,第三步起不做了;
- 一轮 120 秒的时限把等人点头、等设备做事的时间也算进去;
- 轮数用完 / 时间到时,返回的是 success 加一段空白。
"""

from __future__ import annotations

import asyncio
import json
import types

import pytest

from core.openclawd import OpenClawd

TOOLS = [
    {"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
    for n in ("devices__invoke", "file__read")
]


def _call(i, name, args):
    return {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class _Router:
    def __init__(self, script):
        self.script, self.turns, self.last_messages = script, 0, []

    def is_available(self):
        return True

    async def chat_with_tools(self, messages, tools=None, **_kw):
        self.last_messages = [dict(m) for m in messages]
        said = self.script(self.turns, messages)
        self.turns += 1
        return types.SimpleNamespace(
            content=said.get("content"),
            tool_calls=said.get("tool_calls"),
            input_tokens=1,
            output_tokens=1,
            provider="p",
            model="m",
        )


async def _run(script, dispatch, **kw):
    agent, router, done = OpenClawd(), _Router(script), []
    agent._get_router = lambda: router

    async def _dispatch(name, args):
        done.append((name, args))
        return await dispatch(name, args)

    agent._dispatch_tool_call = _dispatch
    out = await agent._react_loop([{"role": "user", "content": "做件事"}], TOOLS, **kw)
    return out, done, router


async def _ok(_name, _args):
    return {"success": True, "result": "ok"}


@pytest.mark.asyncio
async def test_five_different_steps_on_one_phone_all_happen():
    steps = [
        {"action": "open_app"},
        {"action": "tap", "x": 1},
        {"action": "type", "text": "hi"},
        {"action": "tap", "x": 2},
        {"action": "back"},
    ]
    out, done, _ = await _run(
        lambda i, _m: {"tool_calls": [_call(i, "devices__invoke", steps[i])]} if i < 5 else {"content": "好了"}, _ok
    )
    assert [a for _, a in done] == steps
    assert out["response"] == "好了"


@pytest.mark.asyncio
async def test_a_batch_of_reads_is_not_cut_short():
    batch = {"tool_calls": [_call(j, "file__read", {"path": str(j)}) for j in range(4)]}
    _, done, _ = await _run(lambda i, _m: batch if i == 0 else {"content": "读完了"}, _ok)
    assert len(done) == 4


@pytest.mark.asyncio
async def test_the_very_same_call_three_times_running_is_still_stopped():
    _, done, router = await _run(
        lambda i, _m: {"tool_calls": [_call(i, "file__read", {"path": "a"})]} if i < 4 else {"content": "行"}, _ok
    )
    assert len(done) == 2
    assert "同样的参数" in router.last_messages[-1]["content"]


@pytest.mark.asyncio
async def test_time_spent_waiting_for_a_person_is_not_charged_to_the_turn():
    from core.human_wait import waiting_for_human

    async def _approved_late(_name, _args):
        async with waiting_for_human():
            await asyncio.sleep(1.2)
        return {"success": True, "result": "批准了,做完了"}

    out, _, _ = await _run(
        lambda i, _m: {"tool_calls": [_call(i, "devices__invoke", {})]} if i == 0 else {"content": "办好了"},
        _approved_late,
        timeout=0.6,
    )
    assert out["response"] == "办好了"


@pytest.mark.asyncio
async def test_out_of_steps_the_model_says_what_was_and_was_not_done():
    def script(i, messages):
        if "不能再调用工具" in str(messages[-1]["content"]):
            return {"content": "点了三下,还差提交,要接着做吗?"}
        return {"tool_calls": [_call(i, "devices__invoke", {"n": i})]}

    out, _, _ = await _run(script, _ok, max_iterations=3)
    assert out["hit_max_iterations"] is True
    assert out["response"] == "点了三下,还差提交,要接着做吗?"


@pytest.mark.asyncio
async def test_out_of_time_mid_call_never_ends_in_silence():
    async def _stuck(_name, _args):
        await asyncio.sleep(30)

    out, _, router = await _run(
        lambda i, _m: {"tool_calls": [_call(i, "devices__invoke", {"n": i})]}, _stuck, timeout=0.3
    )
    assert "还没做完" in out["response"]
    asked = {c["id"] for m in router.last_messages for c in m.get("tool_calls") or []}
    answered = {m.get("tool_call_id") for m in router.last_messages if m["role"] == "tool"}
    assert asked <= answered, "有调用没配上结果,厂商会拒绝这次请求"


# ── 子 Agent 的循环(core/agent/react_loop.py)也一样 ────────────────────────────────


def _sub_loop(replies, **kw):
    from types import SimpleNamespace

    from core.agent.react_loop import run_react_tool_loop

    did = []

    async def llm(messages):
        step = replies.pop(0)
        if isinstance(step, str):
            return SimpleNamespace(content=step, tool_calls=None)
        call = {"id": f"c{len(did)}", "type": "function", "function": {"name": step[0], "arguments": step[1]}}
        return SimpleNamespace(content="", tool_calls=[call])

    async def dispatch(name, args):
        did.append((name, args))
        return {"success": True, "result": "ok"}

    return asyncio.run(run_react_tool_loop(messages=[], llm_call=llm, dispatch_tool=dispatch, **kw)), did


def test_a_sub_agent_may_do_the_same_thing_twice():
    from core.agent.react_loop import ReactConfig

    cfg = ReactConfig()
    back = ("press_back", "{}")
    out, did = _sub_loop([back, back, "回到桌面了"], max_iterations=8, loop_detection_window=cfg.loop_detection_window)
    assert len(did) == 2 and out.stop_reason == "final" and out.final_response.content == "回到桌面了"


@pytest.mark.parametrize(
    "limits, why", [({"max_iterations": 2}, "max_iterations"), ({"max_iterations": 9}, "loop_detected")]
)
def test_a_sub_agent_that_is_stopped_says_what_it_did(limits, why):
    steps = [("tap", "{}")] * (2 if why == "max_iterations" else 3)
    out, _ = _sub_loop([*steps, "点了两下,还没打开"], loop_detection_window=3, **limits)
    assert out.stop_reason == why
    assert out.final_response.content == "点了两下,还没打开"
