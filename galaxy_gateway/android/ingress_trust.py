"""galaxy_gateway/android/ingress_trust.py — 这条连接上的发送方，认证过没有。

为什么需要它
============
规范入口把一帧帧消息交给各个处理器，而处理器各自并不知道"这帧是不是一个认证过的
设备发的"。对只读/记账类消息这没关系；但手表发来的 ``command`` 会**进智能体的主链**
（语音提问），也会**回答待决策**（批准一次高风险操作）——这两件事不能让一条没认证过的
连接去做。

"认证过"的定义（认证开启时）：

* 这条连接上收到过 ``auth_ok``（``handle_auth`` 记下，并绑定当时的连接对象），或者
* 这台设备已经在**这条连接上**成功登记（``device_register`` 在认证不过时会被拒，
  登记成功本身就说明凭证验过）。

两条都按**连接对象**判，不按 device_id 判：否则另开一条连接、自报同一个 device_id，
就能借用别人的认证结果。认证关闭时（开放网关模式）一律放行 —— 与 ``handle_auth``
回 ``auth_enforced=false`` 的诚实口径一致。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from core.participant_admission import drop_credentials

logger = logging.getLogger(__name__)


def sender_is_trusted(bridge: Any, websocket: Any, device_id: str) -> bool:
    """这条连接上、自称 ``device_id`` 的发送方，是否已经通过认证。"""
    try:
        from core.auth import is_auth_enabled

        if not is_auth_enabled():
            return True
    except Exception:  # noqa: BLE001 — 认证模块不可用时按"需要认证"处理（fail-closed）
        pass

    if websocket is None or not device_id:
        return False

    state = (getattr(bridge, "_connection_auth_state", None) or {}).get(device_id) or {}
    ref = state.get("ws")
    if state.get("authenticated") and callable(ref) and ref() is websocket:
        return True

    device = (getattr(bridge, "_devices", None) or {}).get(device_id)
    return device is not None and getattr(device, "websocket", None) is websocket


#: 没认证也受理的帧：只有「证明自己是谁」这两种。登记自己会验凭证，不过就拒。
PRE_AUTH_TYPES = frozenset({"auth", "device_register"})

#: 处理器自己查认证、并按各自形状回绝的帧（手表按 ``command_result`` 认领回包，换成通用的回绝它就认不出来）。
SELF_GUARDED_TYPES = frozenset({"command", "a2a", "voice_call_start", "voice_call_end", "voice_ice", "voice_interrupt"})


def connection_identities(bridge: Any, websocket: Any) -> List[str]:
    """这条连接上认证过 / 登记过的设备（通常一台）；还没认证过是空的。"""
    if websocket is None:
        return []
    found: List[str] = []
    for device_id, state in list((getattr(bridge, "_connection_auth_state", None) or {}).items()):
        ref = state.get("ws")
        if state.get("authenticated") and callable(ref) and ref() is websocket:
            found.append(str(device_id))
    for device_id, device in list((getattr(bridge, "_devices", None) or {}).items()):
        if getattr(device, "websocket", None) is websocket and str(device_id) not in found:
            found.append(str(device_id))
    return found


def _carries_its_own_credential(message: Dict[str, Any]) -> bool:
    """帧自己（或握手头里的 Bearer，入口已并进帧里）带着签给这台设备的有效凭证。"""
    from core.participant_admission import evaluate_ingress_authentication

    return bool(evaluate_ingress_authentication(message).get("token_valid"))


def admit_frame(bridge: Any, websocket: Any, message: Dict[str, Any], msg_type: str) -> bool:
    """这一帧能不能交给处理器(没有连接的是内部调用,放行)。受理了就把登录凭证从帧里拿掉 ——
    登记 / 认证的处理器自己还要验,留给它们。"""
    if websocket is not None and not _admitted(bridge, websocket, message, msg_type):
        return False
    if msg_type not in PRE_AUTH_TYPES:
        drop_credentials(message)
    return True


def _admitted(bridge: Any, websocket: Any, message: Dict[str, Any], msg_type: str) -> bool:
    """**默认不能**，例外只有 :data:`PRE_AUTH_TYPES`。

    此前是反过来的：默认受理，少数几个处理器自己记得查。于是没带令牌的连接照样能替别的设备报能力、
    打心跳、把一整段任务交给智能体去跑。

    连接已经认证成设备 A、帧里却自称 B 时，这一帧算 A 的（``message`` 就地改写并留一行日志）：手机早先的
    版本登记用一个 id、回结果用另一个，按自称的算，结果会落到一台不存在的设备头上；而算成 A 的，
    谁也没法借此冒充 B。
    """
    if msg_type in PRE_AUTH_TYPES or msg_type in SELF_GUARDED_TYPES:
        return True
    claimed = str(message.get("device_id") or "").strip()
    if sender_is_trusted(bridge, websocket, claimed) or _carries_its_own_credential(message):
        return True
    owners = connection_identities(bridge, websocket)
    if not owners:
        return False
    owner = owners[0]
    logger.warning("%s claims device_id=%s on the connection of %s; attributed to the latter", msg_type, claimed, owner)
    message["device_id"] = owner
    payload = message.get("payload")
    if isinstance(payload, dict) and payload.get("device_id") == claimed:
        payload["device_id"] = owner
    return True


def forget_connection_auth(bridge: Any, device_id: str, websocket: Any) -> None:
    """连接断开时作废这条连接上的认证结果（只作废绑在**这条**连接上的，别的连接不受影响）。"""
    table = getattr(bridge, "_connection_auth_state", None)
    ref = ((table or {}).get(device_id) or {}).get("ws")
    if websocket is not None and callable(ref) and ref() is websocket:
        table.pop(device_id, None)
