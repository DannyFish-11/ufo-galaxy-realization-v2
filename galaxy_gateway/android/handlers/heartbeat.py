"""
galaxy_gateway/android/handlers/heartbeat.py

Handles heartbeat, device status, and agent ping messages.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any, Dict

from core import device_state
from core.tailnet_self_join import sign_in_for, way_in_for
from galaxy_gateway.android.message_builder import MessageBuilder

if TYPE_CHECKING:
    from galaxy_gateway.android_bridge import AndroidBridge

from galaxy_gateway.android.handlers import mesh_mirror

logger = logging.getLogger(__name__)


async def handle_heartbeat(bridge: "AndroidBridge", websocket: Any, message: Dict[str, Any]) -> Dict[str, Any]:
    """处理心跳，未注册设备仍回 ACK 并输出警告。

    Heartbeat flow (PR-2):
    1. Patch canonical runtime state in UDM (last_heartbeat + ONLINE).
    2. Keep local transport cache in sync for operational use.
    """
    device_id = message.get("device_id")

    # Step 1 — canonical patch to UDM.
    bridge._patch_heartbeat_to_udm(device_id)

    # 设备此刻的状态跟着心跳来(core/device_state.py):带了就整份记下(替换上一份),没带就不动
    state = device_state.carried(message)
    if device_id and state is not None:
        device_state.record(device_id, state)

    # 没有浏览器的设备(手表)要登录 Tailscale:请这台电脑替它打开登录页
    sign_in_url = (message.get("payload") or {}).get("sign_in_url")
    if device_id and sign_in_url:
        await asyncio.to_thread(sign_in_for, device_id, str(sign_in_url))

    # Step 2 — update local transport cache.
    async with bridge._lock:
        if device_id in bridge._devices:
            # 根因：_devices 为 transport cache（SSOT 在 UDM，上方已 _patch_*_to_udm）；
            # 传输层心跳字段写入封装到 AndroidDevice.mark_heartbeat()，避免下标直写。
            bridge._devices[device_id].mark_heartbeat()
            bridge._sync_device_router_session(
                device_id,
                connected=True,
            )
        else:
            logger.warning(
                "Heartbeat from unregistered device: device_id=%s; ACK sent",
                device_id,
            )

    # 网格镜像:HEARTBEAT_ACK 是心跳的应答半边。设备的心跳本身已经上了网格
    # (publish_heartbeat),应答不上去的话,网格里只看得到"设备还在喊",看不到
    # "中心听见了" —— 判不出是设备掉线还是中心没在处理。
    mesh_mirror.mirror_heartbeat_ack(device_id, message)

    return {**MessageBuilder.heartbeat_ack(device_id), **await asyncio.to_thread(way_in_for, device_id)}


async def handle_device_status(bridge: "AndroidBridge", websocket: Any, message: Dict[str, Any]) -> Dict[str, Any]:
    """处理旧的 ``device_status`` 帧(电量等)。

    新版设备的状态跟着心跳走(``payload.state``);这条旧帧照认一个版本,电量、充电、屏幕读成同一个形状
    (``core/device_state.py``)记下,其余的键不收。
    """
    device_id = message.get("device_id")
    status_payload = message.get("status") or message.get("payload") or {}

    # Step 1 — canonical patch to UDM (update last_seen + 读成设备状态记下).
    if device_id:
        bridge._patch_runtime_state_to_udm(device_id, {}, source="android_bridge_status")
        state = device_state.from_status_report(status_payload)
        if state:
            device_state.store(device_id, state)

    # Step 2 — update local transport cache.
    async with bridge._lock:
        if device_id in bridge._devices:
            # 根因：_devices 为 transport cache（SSOT 在 UDM，上方已 _patch_*_to_udm）；
            # 传输层心跳字段写入封装到 AndroidDevice.mark_heartbeat()，避免下标直写。
            bridge._devices[device_id].mark_heartbeat()
            bridge._sync_device_router_session(
                device_id,
                connected=True,
            )

    logger.info(
        "Device status update: device_id=%s status=%s",
        device_id,
        status_payload,
    )

    return {
        "version": "3.0",
        "type": "device_status_ack",
        "message_id": str(uuid.uuid4()),
        "device_id": device_id,
        "timestamp": int(time.time() * 1000),
        "status": "received",
    }


async def handle_agent_ping(bridge: "AndroidBridge", websocket: Any, message: Dict[str, Any]) -> Dict[str, Any]:
    """处理 agent_ping 请求，返回 heartbeat_ack"""
    device_id = message.get("device_id")
    logger.debug("Agent ping from %s", device_id)
    return MessageBuilder.heartbeat_ack(device_id)


async def handle_agent_status(bridge: "AndroidBridge", websocket: Any, message: Dict[str, Any]) -> Dict[str, Any]:
    """处理 agent_status（readiness/posture 证据）.

    Android posture gating: if the status payload carries a
    ``source_runtime_posture`` or ``posture`` field the canonical
    posture for the device's active registry session is updated so that
    dispatch target selection reflects the device's real runtime state.
    """
    device_id = message.get("device_id")
    status_payload = message.get("status") or message.get("payload") or {}

    if device_id:
        meta_patch: Dict[str, Any] = {}
        if isinstance(status_payload, dict) and status_payload:
            meta_patch["metadata"] = {"agent_status_report": status_payload}
        bridge._patch_runtime_state_to_udm(device_id, meta_patch, source="android_bridge.agent_status")

        # Android posture gating: propagate the device's current participation
        # posture into the attached runtime session registry so that dispatch
        # target selection gates on actual posture rather than the default set
        # at registration time.
        if isinstance(status_payload, dict):
            _posture_hint = status_payload.get("source_runtime_posture") or status_payload.get("posture")
            if _posture_hint:
                try:
                    from core.attached_runtime_session_registry import (
                        update_session_posture,
                    )

                    update_session_posture(
                        device_id,
                        str(_posture_hint),
                        metadata={"posture_source": "agent_status"},
                    )
                    logger.debug(
                        "android_bridge: updated posture device_id=%s posture=%s",
                        device_id,
                        _posture_hint,
                    )
                except Exception as _posture_exc:
                    logger.debug(
                        "android_bridge: update_session_posture non-fatal:" " device_id=%s error=%s",
                        device_id,
                        _posture_exc,
                    )

    async with bridge._lock:
        if device_id in bridge._devices:
            # 根因：_devices 为 transport cache（SSOT 在 UDM，上方已 _patch_*_to_udm）；
            # 传输层心跳字段写入封装到 AndroidDevice.mark_heartbeat()，避免下标直写。
            bridge._devices[device_id].mark_heartbeat()
            bridge._sync_device_router_session(device_id, connected=True)

    return {
        "version": "3.0",
        "type": "agent_status_ack",
        "message_id": str(uuid.uuid4()),
        "device_id": device_id,
        "timestamp": int(time.time() * 1000),
        "status": "received",
    }
