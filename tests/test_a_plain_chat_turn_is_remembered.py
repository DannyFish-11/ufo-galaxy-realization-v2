"""纯聊天的一轮也进会话(第 8 轮真跑发现)。

内核按意图分流:``chat_only`` 在分流处直接返回,而「记录会话」那一步在执行路的末尾 —— 纯聊天从来不记。
真跑:``你好呀`` 之后 ``GET /api/v1/sessions/<id>/history`` 是空的;面板重开看不到这段对话,
下一轮交给模型的上下文里也没有上一句。执行路(``task_execute``)的会话一直是有的。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest


def _fresh_kernel():
    from core.agent import kernel as kernel_mod

    kernel_mod._kernel = None
    kernel_mod.AgentKernel._instance = None
    return kernel_mod.get_kernel()


@pytest.mark.asyncio
@pytest.mark.parametrize("success, recorded", [(True, True), (False, False)])
async def test_a_chat_turn_goes_into_the_session(success, recorded):
    from core.agent.execution_planner import ExecutionResult
    from core.agent.intent_router import IntentMode

    kernel = _fresh_kernel()
    seen = []

    kernel._ensure_components()
    kernel._llm_router = object()
    reply = "你好,我在。" if success else "任务执行失败：网断了"
    done = ExecutionResult(success=success, mode="single_agent", reply=reply)

    async def fake_record(session_id, user_msg, assistant_msg, **kwargs):
        seen.append((session_id, user_msg, assistant_msg))

    with (
        patch.object(kernel._planner, "execute", new_callable=AsyncMock, return_value=done),
        patch.object(kernel, "_record_session", side_effect=fake_record),
    ):
        result = await kernel.handle_message("你好呀", session_id="chat-remembered")

    assert result.mode == IntentMode.CHAT_ONLY
    if recorded:
        assert seen == [("chat-remembered", "你好呀", "你好,我在。")]
    else:
        assert seen == [("chat-remembered", "你好呀", "")], "你说的要记;那句报错不是它说的话,不记"


@pytest.mark.asyncio
@pytest.mark.parametrize("source, kept", [("chat", ["看这张"]), ("ambient", [])])
async def test_a_turn_cut_off_from_outside_still_keeps_what_you_said(monkeypatch, source, kept):
    """真跑发现的:/chat/stream 等到 90 秒把这一轮取消,你那句话和图都没进历史,下一句「那张图」它说没收到过。"""
    import core.presence_line as line

    kernel = _fresh_kernel()
    seen = []

    async def fake_record(session_id, user_msg, assistant_msg, **kwargs):
        seen.append((user_msg, assistant_msg, kwargs["multimodal_context"]))

    async def never(*args, **kwargs):
        await asyncio.sleep(999)

    monkeypatch.setattr(line, "background_turn", lambda: source in line.BACKGROUND_SOURCES)
    monkeypatch.setattr("core.agent.kernel.background_turn", line.background_turn)
    with patch.object(kernel, "_process", never), patch.object(kernel, "_record_session", side_effect=fake_record):
        turn = asyncio.create_task(kernel.handle_message("看这张", session_id="s", multimodal_context="图"))
        await asyncio.sleep(0.05)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert seen == [(said, "", "图") for said in kept]

        seen.clear()  # 内核自己的时限也一样
        assert (await kernel.handle_message("看这张", session_id="s", multimodal_context="图", timeout=0.05)).error
        assert seen == [(said, "", "图") for said in kept]
