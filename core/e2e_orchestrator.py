"""
Galaxy - 端到端编排器（便捷接口）
================================

**Architecture role: CONVENIENCE FACADE over the canonical execution chain**
------------------------------------------------------------------------------
``e2e_orchestrator`` is a **convenience facade** — it is NOT a parallel
top-level orchestration authority.  All actual execution passes through the
canonical chain::

    process_wake_event()          ← facade entry (this module)
        → DesktopPresenceRuntime  ← runtime shell
            → OpenClawd           ← subject/execution core (authority)
                → CommandRouter   ← canonical orchestration authority
                    → DeviceRouter ← canonical device dispatch authority

This module MUST NOT hold independent dispatch authority or bypass OpenClawd.
Any new orchestration feature should be added to OpenClawd / CommandRouter,
with this facade simply delegating to those components.

E2E_ORCHESTRATOR_ROLE sentinel: "convenience_facade"

唤醒事件经 :func:`process_wake_event` 进来，委托给 DesktopPresenceRuntime（控制面）。
对话与任务的入口在 ``core/routes/chat.py`` 等路由，同样直接进 DesktopPresenceRuntime。

"""

import logging
from typing import Any, Dict, Optional

from core import upper_ports

logger = logging.getLogger("Galaxy.E2EOrchestrator")

# ---------------------------------------------------------------------------
# Architecture role declaration
# ---------------------------------------------------------------------------

E2E_ORCHESTRATOR_ROLE: str = "convenience_facade"
"""Role sentinel: e2e_orchestrator is a convenience facade over the canonical
execution chain (OpenClawd → CommandRouter → DeviceRouter).  It MUST NOT act
as an independent orchestration authority."""


# ---------------------------------------------------------------------------
# PR-2: Multi-device execution entry point — always routes through TaskGraph
# ---------------------------------------------------------------------------


async def process_wake_event(
    device_id: str,
    wake_word: str,
    task_type: str = "general",
    extra: Optional[Dict] = None,
) -> Dict[str, Any]:
    """
    处理唤醒事件 — 创建会话并准备接收用户输入。

    Args:
        device_id: 唤醒来源设备
        wake_word: 唤醒词
        task_type: 任务类型 (voice/visual/general)
        extra: 附加数据

    Returns:
        {"session_id": str, "status": str}
    """
    try:
        session_roaming = upper_ports.resolve("gateway.session_roaming.session_roaming")

        session = session_roaming.create_session(
            device_id=device_id,
            wake_word=wake_word,
            meta={"task_type": task_type, **(extra or {})},
        )
        logger.info(f"唤醒事件已处理: device={device_id} wake_word={wake_word} " f"session={session.session_id}")
        return {
            "session_id": session.session_id,
            "status": "session_created",
            "device_id": device_id,
        }
    except Exception as e:
        logger.error(f"唤醒事件处理失败: {e}")
        return {"session_id": "", "status": "error", "error": str(e)}
