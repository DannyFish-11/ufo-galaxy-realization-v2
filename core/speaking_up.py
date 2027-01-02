"""智能体自己开口的话,怎么到你这里 —— 自发注意力、定时提醒、重启后接着做完的事,都走这一处。

一句没人等着的话要做到三件事:面板上此刻看得见;记进当前对话主线(面板重开也在,接着回它一句时
它记得自己说过);你能听见 —— 是在手机上托付的事,就回到那台手机,不在电脑上念。

任何一步失败只记日志,不影响其余几步:面板没开,不该连声音也没有。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Tuple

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


async def tell_person(
    text: str, *, source: str, device_id: str = "", recorded: bool = False, aloud: bool = True
) -> None:
    """把一件你托付过的事的结果告诉你。``device_id``:当初在哪台设备上托付的(空 = 电脑)。

    ``recorded``:这段话已经由智能体主循环记进对话了,只推面板、不再记一遍。``aloud``:要不要出声。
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
    if (
        aloud
        and not be_quiet(source)
        and not await in_live_talk(f"【提醒】用一两句话告诉他(全文已经在他面板上了):{text[:600]}")
    ):
        _aloud(text, source)


async def do_and_tell(
    message: str, *, source: str, device_id: str = "", session_id: str = "", about: str = "", seen: Any = None
) -> Tuple[bool, str]:
    """替你去做一件此刻没人等着的事,做完把结果告诉你;没做成也要说,不能悄悄没了。返回(成没成,原因或回答)。

    走的是和说话同一条路、同一条对话主线:能用的工具一样,危险动作照样先问。``seen``:随这件事发来的图片 / 声音。
    """
    from core.conversation_mainline import mainline_session_id
    from core.desktop_presence_runtime import get_desktop_presence_runtime

    try:
        out = await get_desktop_presence_runtime().handle_request(
            message=message,
            source=source,
            device_id=device_id or None,
            session_id=session_id or mainline_session_id(create=True) or None,
            multimodal_context=seen,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s: 「%s」没做成: %s", source, about, exc)
        out = {"success": False, "error": str(exc)}
    return await tell_outcome(out, source=source, about=about or message, device_id=device_id)


async def tell_outcome(
    out: Dict[str, Any], *, source: str, about: str, device_id: str = "", aloud: bool = True
) -> Tuple[bool, str]:
    """一件没人等着的事有了结果(``handle_request`` 的返回):告诉他。他自己叫停的不用再说。返回(成没成,原因或回答)。"""
    if out.get("stopped"):
        return False, "被停下了"
    ok, text, why = bool(out.get("success")), str(out.get("response") or "").strip(), str(out.get("error") or "")
    if ok:
        said = text or f"「{about}」做完了。"
        await tell_person(said, source=source, device_id=device_id, recorded=bool(text), aloud=aloud)
    else:
        why = why or text or "没说原因"
        await tell_person(f"「{about}」没做成:{why}", source=source, device_id=device_id, aloud=aloud)
    return ok, text if ok else why


async def in_live_talk(note: str) -> bool:
    """正开着实时对话:交给那个声音说,它说出口的自己会上面板、进对话。没开着返回 False。"""
    try:
        from core.voice_duplex_dialog import live_dialog

        dialog = live_dialog()
        return dialog is not None and await dialog.speak_up(note)
    except Exception as exc:  # noqa: BLE001
        logger.debug("没能交给实时对话说: %s", exc)
        return False


def be_quiet(source: str) -> bool:
    """此刻只写在面板上、不出声:你说了「先别说话」;或者有设备报「别打扰」,而这件事是它自己要做的。"""
    from core.interruptibility_registry import get_interruptibility_registry
    from core.presence_line import BACKGROUND_SOURCES
    from core.voice_dialog_policy import get_dialog_policy

    try:
        if get_dialog_policy().is_holding():
            return True
        return source in BACKGROUND_SOURCES and get_interruptibility_registry().is_blocked()
    except Exception as exc:  # noqa: BLE001
        logger.debug("查不到此刻该不该出声(按可以处理): %s", exc)
        return False


async def _on_device(device_id: str, text: str) -> bool:
    """回到当初托付的那台设备。装着桥接 Agent 的(手机)写进它的对话;别的调它自己报的消息动作,长了截短 ——
    结尾的「…」就是「全文在对话里」,手表同步对话时换成整句。"""
    from core.interaction.agent_message import dispatch_notify_tool, message_action
    from core.phone_bridge import say_to_device

    try:
        if await say_to_device(device_id, text):
            return True
        spec = ((message_action(device_id).get("params") or {}).get("properties") or {}).get("text") or {}
        limit = int(spec.get("maxLength") or 0)
        if 0 < limit < len(text):
            text = text[: limit - 1] + "…"
        out = await dispatch_notify_tool({"text": text, "device_ids": [device_id]})
    except Exception as exc:  # noqa: BLE001
        out = {"success": False, "reasons": str(exc)}
    if not out.get("success"):
        logger.info("没送到设备 %s,改在电脑上说: %s", device_id, out.get("reasons") or out.get("error"))
    return bool(out.get("success"))


def _aloud(text: str, source: str) -> None:
    try:
        from core.speech_output import speak_response

        speak_response(text, source=source)
    except Exception as exc:  # noqa: BLE001
        logger.debug("没念出来: %s", exc)


__all__ = ["be_quiet", "do_and_tell", "in_live_talk", "put_in_conversation", "tell_outcome", "tell_person"]
