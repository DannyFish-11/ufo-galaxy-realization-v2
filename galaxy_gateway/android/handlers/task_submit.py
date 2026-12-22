"""
galaxy_gateway/android/handlers/task_submit.py

Handles task_execute and task_submit messages.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any, Dict, Optional

from galaxy_gateway.android.message_builder import MessageBuilder

if TYPE_CHECKING:
    from galaxy_gateway.android_bridge import AndroidBridge

logger = logging.getLogger(__name__)


async def handle_task_execute(
    bridge: "AndroidBridge", websocket: Any, message: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """处理 task_execute 请求"""
    device_id = message.get("device_id")
    # task_id 优先；若客户端未提供则回退到 message_id（兼容旧版协议）
    task_id = message.get("task_id") or message.get("message_id")
    task_type = message.get("task_type", "generic")
    payload = message.get("payload", {})
    logger.info(
        "Task execute request from %s: task_id=%s, type=%s",
        device_id,
        task_id,
        task_type,
    )

    async with bridge._lock:
        if device_id in bridge._devices:
            bridge._devices[device_id].current_task_id = task_id

    return MessageBuilder.task_assign(
        device_id=device_id,
        task_id=task_id,
        task_type=task_type,
        payload=payload,
    )


async def handle_task_submit(
    bridge: "AndroidBridge", websocket: Any, message: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """处理 TASK_SUBMIT — Android → Gateway 的自然语言任务提交。

    人在手机上说了一句话：交给 DesktopPresenceRuntime → OpenClawd 跑完一整轮，把**回答**以 ``response``
    发回手机显示；没跑成发 ``error``，说清是什么没成。

    此前两种情况都回 ``task_assign``：把回答（或者报错文字）填进 ``goal``、再标上「由手机本地执行」——
    问一句「几点了」，手机收到的是一个叫「现在是下午三点。」的屏幕操作目标，真的会去点屏幕。要手机动手
    的时候，智能体这一轮里自己会派（设备工具 / 桥接 Agent），不靠把这句回答再当目标发一遍。
    """
    # get()'s {} default only applies when the key is absent; a present-but-None
    # (or non-dict) payload from an Android sender would make payload.get(...)
    # an AttributeError and crash this Step-3 handler.  Normalise to a dict.
    payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
    device_id = message.get("device_id") or payload.get("device_id", "unknown")
    from core.conversation_mainline import window_conversation_id

    session_id = window_conversation_id(payload.get("session_id") or message.get("session_id") or "")
    trace_id = message.get("trace_id") or f"trace_{uuid.uuid4().hex[:12]}"
    task_id = payload.get("task_id") or message.get("task_id") or str(uuid.uuid4())
    # Likewise guard a present-but-None task_text: None.strip() would crash.
    task_text = (payload.get("task_text") or "").strip()

    if not task_text:
        return MessageBuilder.error(
            device_id,
            "INVALID_TASK_SUBMIT",
            "task_submit missing or empty 'task_text' field",
            correlation_id=task_id,
        )

    logger.info(
        "TASK_SUBMIT received: task_id=%s device_id=%s session_id=%s text=%r",
        task_id,
        device_id,
        session_id,
        task_text[:80],
    )

    entry_mode = str(message.get("entry_mode", "local")).lower()

    result: Dict[str, Any] = {"success": False, "response": "Processing failed"}

    try:
        from core.desktop_presence_runtime import get_desktop_presence_runtime

        runtime = get_desktop_presence_runtime()
        result = await runtime.handle_request(
            message=task_text,
            source="chat",
            device_id=device_id,
            session_id=session_id,
            entry_mode=entry_mode,
        )
    except Exception as runtime_err:
        logger.error(
            "TASK_SUBMIT: DesktopPresenceRuntime 处理失败 | task_id=%s error=%s",
            task_id,
            runtime_err,
            exc_info=True,
        )
        return MessageBuilder.error(
            device_id,
            "RUNTIME_ERROR",
            f"Subject core processing error: {runtime_err}",
            correlation_id=task_id,
        )

    success = result.get("success", False)
    response_text = result.get("response", "") or str(result.get("reply", ""))
    runtime_session_id = result.get("runtime_session_id", "")

    if not success or not response_text.strip():
        why = str(result.get("error") or response_text or "中心没有给出回答").strip()
        logger.warning("TASK_SUBMIT failed: task_id=%s reason=%s", task_id, why[:200])
        return MessageBuilder.error(
            device_id,
            "TASK_FAILED",
            response_text.strip() or why,
            details={"task_id": task_id, "reason": why, "trace_id": trace_id},
            correlation_id=task_id,
        )

    logger.info("TASK_SUBMIT answered: task_id=%s chars=%d", task_id, len(response_text))
    return MessageBuilder.response(
        device_id,
        response_text,
        task_id=task_id,
        session_id=session_id,
        runtime_session_id=runtime_session_id,
        trace_id=trace_id,
    )
