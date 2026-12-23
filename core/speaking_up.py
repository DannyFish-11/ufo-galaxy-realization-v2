"""智能体自己开口的话,怎么到你这里 —— 自发注意力、定时提醒、重启后接着做完的事,都走这一处。

一句没人等着的话要做到三件事:面板上此刻看得见;记进当前对话主线(面板重开也在,接着回它一句时
它记得自己说过);你能听见 —— 是在手机上托付的事,就回到那台手机,不在电脑上念。

任何一步失败只记日志,不影响其余几步:面板没开,不该连声音也没有。
"""

from __future__ import annotations

import logging

logger = logging.getLogger("Galaxy.SpeakingUp")


async def put_in_conversation(text: str, *, source: str = "ambient") -> str:
    """推到面板,并作为一轮助手发言记进对话主线(判据见 core/conversation_mainline.py)。返回主线会话 id。"""
    try:
        from core.lumiv_websocket_bridge import emit_conversation

        emit_conversation("ai", text, source=source)
    except Exception as exc:  # noqa: BLE001
        logger.debug("自己开口的话没推到面板: %s", exc)
    try:
        from core.conversation_mainline import mainline_session_id
        from core.session_memory_facade import record_session_turn

        sid = mainline_session_id(create=True)
        if sid:
            await record_session_turn(
                conversation_session_id=sid,
                role="assistant",
                content=text,
                metadata={"channel": "ambient", "source": f"{source}_speak"},
            )
        return sid
    except Exception as exc:  # noqa: BLE001
        logger.debug("自己开口的话没记进对话主线: %s", exc)
        return ""


async def tell_person(text: str, *, source: str, device_id: str = "", recorded: bool = False) -> None:
    """把一件你托付过的事的结果告诉你。``device_id``:当初在哪台设备上托付的(空 = 电脑)。

    ``recorded``:这段话已经由智能体主循环记进对话了,只推面板、不再记一遍。
    """
    text = (text or "").strip()
    if not text:
        return
    if recorded:
        try:
            from core.lumiv_websocket_bridge import emit_conversation

            emit_conversation("ai", text, source=source)
        except Exception as exc:  # noqa: BLE001
            logger.debug("结果没推到面板: %s", exc)
    else:
        await put_in_conversation(text, source=source)
    if device_id and await _on_device(device_id, text):
        return
    _aloud(text, source)


async def _on_device(device_id: str, text: str) -> bool:
    try:
        from core.interaction.agent_message import dispatch_notify_tool

        out = await dispatch_notify_tool({"text": text, "device_ids": [device_id]})
    except Exception as exc:  # noqa: BLE001
        out = {"success": False, "reasons": str(exc)}
    if not out.get("success"):
        logger.info("没送到设备 %s,改在电脑上说: %s", device_id, out.get("reasons") or out.get("error"))
    return bool(out.get("success"))


def _aloud(text: str, source: str) -> None:
    try:
        from core.speech_output import speak_response
        from core.voice_dialog_policy import get_dialog_policy

        if get_dialog_policy().is_holding():  # 你说了「先别说话」:面板上有,就不出声
            return
        speak_response(text, source=source)
    except Exception as exc:  # noqa: BLE001
        logger.debug("没念出来: %s", exc)


__all__ = ["put_in_conversation", "tell_person"]
