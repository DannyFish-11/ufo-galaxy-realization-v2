from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional

from core.conversation_mainline import DEFAULT_MAINLINE_OWNER, conversation_owner, mainline_session_id
from core.schemas.ugcp.shared import (
    normalize_conversation_session_id,
    normalize_runtime_attachment_session_id,
)
from core.session_manager import get_session_manager


@dataclass(frozen=True)
class CanonicalSessionIdentity:
    conversation_session_id: str
    control_session_id: str
    runtime_attachment_session_id: str = ""
    user_id: str = ""
    device_id: str = ""
    source_session_id: str = ""

    def as_metadata(self) -> Dict[str, str]:
        return {
            "conversation_session_id": self.conversation_session_id,
            "control_session_id": self.control_session_id,
            "runtime_attachment_session_id": self.runtime_attachment_session_id,
            "user_id": self.user_id,
            "device_id": self.device_id,
            "source_session_id": self.source_session_id,
        }


def _conversation_without_id(owner: str) -> str:
    """没带会话号的话归哪条：智能体主人的 → 对话主线（几扇窗口共用）；明说是别的用户的 → 他自己那条。"""
    if owner == DEFAULT_MAINLINE_OWNER:
        sid = mainline_session_id(create=True)
        if sid:
            return sid
    return get_session_manager().get_or_create_session_sync(owner, "").conversation_session_id


def build_canonical_session_identity(
    *,
    session_id: str = "",
    user_id: str = "",
    device_id: str = "",
    runtime_session_id: str = "",
    payload: Optional[Any] = None,
    create_session: bool = True,
) -> CanonicalSessionIdentity:
    conversation_session_id = ""
    runtime_attachment_session_id = ""
    owner = conversation_owner(user_id)

    if payload is not None:
        conversation_session_id = normalize_conversation_session_id(payload) or ""
        runtime_attachment_session_id = normalize_runtime_attachment_session_id(payload) or ""

    if not conversation_session_id:
        conversation_session_id = (
            normalize_conversation_session_id(
                {
                    "conversation_session_id": session_id,
                    "control_session_id": session_id,
                    "session_id": session_id,
                }
            )
            or ""
        )

    if not conversation_session_id:
        if create_session:
            conversation_session_id = _conversation_without_id(owner)
        else:
            conversation_session_id = f"session_{uuid.uuid4().hex[:12]}"

    # 跨设备统一上下文:把设备本地/离线自建的 session_id 沿别名链解析到 canonical 主线。
    # 一旦手机的本地会话经 /api/v1/sessions/reconcile 认领到桌面主线,此后无论从哪条
    # 路径(在线 goal_execution / 面板 / 离线补录)带着该本地 id 进来,都归并到同一条主线。
    conversation_session_id = get_session_manager().resolve_session_alias(conversation_session_id)

    if create_session:
        # 同步 ensure（此前调异步 ensure_session → 协程被丢弃、会话其实从未确保）。
        get_session_manager().ensure_session_sync(
            conversation_session_id,
            user_id=owner,
            device_id=device_id or "",
        )

    control_session_id = (
        f"control_{runtime_session_id[:12]}" if runtime_session_id else f"control_{uuid.uuid4().hex[:12]}"
    )

    return CanonicalSessionIdentity(
        conversation_session_id=conversation_session_id,
        control_session_id=control_session_id,
        runtime_attachment_session_id=runtime_attachment_session_id,
        user_id=user_id,
        device_id=device_id,
        source_session_id=session_id or conversation_session_id,
    )
