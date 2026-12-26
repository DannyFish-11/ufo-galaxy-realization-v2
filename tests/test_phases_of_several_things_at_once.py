"""几件事同时在做时,三态各记各的(解耦),对外只显示最靠前的那一档(耦合)。

真后端实测过的样子:A 还在用工具,B 答完了,面板整个变回「静息」。
还有:真正动手的那一刻没有任何地方报,操作电脑几分钟,面板一直停在「理解中」。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import core.lumiv_websocket_bridge as bridge_mod


@pytest.fixture
def bridge(monkeypatch):
    b = bridge_mod.GalaxyPresenceBridge()

    async def _quiet(*_a, **_k):
        return None

    monkeypatch.setattr(b, "_broadcast_state", _quiet)
    return b


def _ev(sid, **payload):
    return SimpleNamespace(runtime_session_id=sid, payload=payload)


async def test_one_finishing_does_not_hide_the_one_still_working(bridge):
    bridge._on_phase_liminal(_ev("A"))
    bridge._on_phase_manifest(_ev("A"))
    bridge._on_phase_liminal(_ev("B"))
    assert (bridge._current_mode, bridge._intent) == ("manifest", 1.0), "有人在动手就是动手"
    bridge._on_phase_silent(_ev("B"))
    assert (bridge._current_mode, bridge._intent) == ("manifest", 1.0)
    bridge._on_phase_silent(_ev("A"))
    assert (bridge._current_mode, bridge._intent) == ("static", 0.0)


async def test_what_it_is_thinking_comes_from_the_one_being_shown(bridge):
    bridge._on_phase_liminal(_ev("A"))
    bridge._on_phase_liminal(_ev("B"))
    bridge._on_continuum_state(_ev("B", liminal_activity="rehearsing"))
    bridge._on_continuum_state(_ev("A", liminal_activity="thinking"))
    assert bridge._liminal_activity == "rehearsing", "两件的 tick 交替来,不能来回翻"
    bridge._on_phase_silent(_ev("B"))
    bridge._on_continuum_state(_ev("A", liminal_activity="thinking"))
    assert bridge._liminal_activity == "thinking"


async def test_thinking_about_something_does_not_silence_its_mouth(bridge):
    """它正念着上一句,又开始想下一件事:「在说话」不能被想事情的心跳抹掉。"""
    bridge._on_phase_liminal(_ev("A"))
    bridge._speaking = True
    bridge._on_intent_update(_ev("A", intent_strength=0.4))
    assert bridge._speaking is True


# ── 相位跟着真正在做的事走 ─────────────────────────────────────────────────────


class _Session:
    def __init__(self):
        self.seen, self.tristate = ["understanding"], SimpleNamespace(value="liminal")
        self.runtime_session_id = "s"

    def enter_liminal_activity(self, activity, summary=None):
        self.seen.append(activity)

    def manifest_hook(self):
        if self.tristate.value == "liminal":
            self.tristate = SimpleNamespace(value="manifest")
            self.seen.append("MANIFEST")


@pytest.fixture
def session():
    from core.liminal_activity import bind_runtime_session, unbind_runtime_session

    s = _Session()
    token = bind_runtime_session(s)
    yield s
    unbind_runtime_session(token)


_TOOLS = [{"type": "function", "function": {"name": "t", "description": "", "parameters": {"type": "object"}}}]


def _call():
    return SimpleNamespace(content="", tool_calls=[{"id": "1", "function": {"name": "t", "arguments": "{}"}}])


async def test_using_a_tool_is_acting(session):
    from core.agent.react_loop import run_react_tool_loop

    replies = [_call(), SimpleNamespace(content="好了", tool_calls=None)]
    seen_when_dispatched = []

    async def llm(_m):
        return replies.pop(0)

    async def dispatch(_n, _a):
        seen_when_dispatched.append(session.tristate.value)
        return {"success": True}

    await run_react_tool_loop(messages=[], llm_call=llm, dispatch_tool=dispatch, max_iterations=3, tools=_TOOLS)
    assert seen_when_dispatched == ["manifest"]


async def test_just_talking_is_not_acting(session):
    from core.agent.react_loop import run_react_tool_loop

    async def llm(_m):
        return SimpleNamespace(content="你好", tool_calls=None)

    await run_react_tool_loop(messages=[], llm_call=llm, dispatch_tool=None, max_iterations=3)
    assert "MANIFEST" not in session.seen


class _Router:
    """推演用的假模型:走一步工具,然后说做完了;裁判说完成。"""

    def __init__(self):
        self.steps = 0

    async def chat_with_tools(self, messages, tools=None, **_kw):
        self.steps += 1
        return _call() if self.steps == 1 else SimpleNamespace(content="完成", tool_calls=None)

    async def chat(self, messages, **_kw):
        return SimpleNamespace(content='{"complete": true}')


async def _mainline(monkeypatch, *, speaks):
    """真的单智能体主路,只换掉模型和工具。"""
    import core.agent.react_loop as react_loop
    import core.openclawd as openclawd
    from core.agent_factory import get_agent_factory

    router, seen = _Router(), {}

    async def _loop(**kw):
        seen["messages"] = list(kw["messages"])
        return SimpleNamespace(
            final_response=SimpleNamespace(content="好", provider="", model=""),
            iterations=1,
            reflection_rounds=0,
            stop_reason="final",
        )

    async def _dispatch(_name, _args):
        return {"success": True, "result": "ok"}

    fake = SimpleNamespace(_collect_tools=lambda: list(_TOOLS), _dispatch_tool_call=_dispatch)
    monkeypatch.setattr(openclawd, "get_openclawd", lambda: fake)
    monkeypatch.setattr(react_loop, "run_react_tool_loop", _loop)
    factory = get_agent_factory(router)
    monkeypatch.setattr(factory, "llm_router", router)
    agent = factory.create_from_template("doer")
    agent.speaks = speaks
    await factory._execute_single_task(agent, {"description": "整理桌面"})
    return seen["messages"], router


async def test_forced_rehearsal_really_happens_on_the_path_people_use(monkeypatch, session):
    """面板上「动手前先推演 · 强制」此前打开也没人执行:它只挂在一条已经不走的路上。"""
    monkeypatch.setenv("GALAXY_LIMINAL_REHEARSAL", "1")
    monkeypatch.setenv("GALAXY_REHEARSAL_CANDIDATES", "1")
    messages, router = await _mainline(monkeypatch, speaks=True)
    assert router.steps == 2
    assert session.seen[:3] == ["understanding", "thinking", "rehearsing"] and session.seen[-1] == "thinking"
    assert messages[-1]["role"] == "system" and "t" in messages[-1]["content"]


async def test_everyday_requests_are_not_slowed_down_by_it(monkeypatch, session):
    monkeypatch.setenv("GALAXY_LIMINAL_REHEARSAL", "auto")
    _, router = await _mainline(monkeypatch, speaks=True)
    assert router.steps == 0 and session.seen == ["understanding", "thinking"]


async def test_a_helper_does_not_rehearse_on_its_own(monkeypatch, session):
    monkeypatch.setenv("GALAXY_LIMINAL_REHEARSAL", "1")
    _, router = await _mainline(monkeypatch, speaks=False)
    assert router.steps == 0


async def test_a_broken_rehearsal_never_blocks_the_work(monkeypatch, session):
    monkeypatch.setenv("GALAXY_LIMINAL_REHEARSAL", "1")

    async def _boom(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(_Router, "chat_with_tools", _boom)
    messages, _ = await _mainline(monkeypatch, speaks=True)
    assert messages
    await asyncio.sleep(0)
