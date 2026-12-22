"""在线设备此刻能不能干活 —— 运维动作(隔离、恢复、重试……)据此开放或关闭。

对每台已附着的设备只问三件事:在什么模式、派给它的活会不会被挡、它自己报的健康状况。
结论只有四种::

    admissible     能干活
    soft_degraded  能连上但干不好(在忙、带病)
    hard_block     派过去一定会被挡
    (读不到)       不计入 —— 读不到不等于有问题,也不等于没问题

判据本身不在这里:能不能派由 :mod:`core.android_mode_gate_policy` 说了算,这里只做汇总。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger("Galaxy.DeviceOperationState")

HARD_BLOCK = "hard_block"
SOFT_DEGRADED = "soft_degraded"
ADMISSIBLE = "admissible"


def _device_state(device_id: str, runtime: Dict[str, Any]) -> Dict[str, Any]:
    from core.android_mode_gate_policy import (
        build_mode_state_for_device,
        evaluate_android_mode_readiness,
        resolve_android_execution_gate_decision,
    )
    from core.unified_execution_governance import classify_canonical_proof_input_diagnosis, is_takeover_active

    mode = build_mode_state_for_device(device_id).mode
    mode = str(getattr(mode, "value", mode))
    readiness = evaluate_android_mode_readiness(device_id)
    blocked_by = ""
    held = False
    if mode == "local":
        pass  # 设备自己在干自己的活:中心不派,也就谈不上被挡
    elif mode != "cross_device":
        blocked_by = "unknown_mode"
    elif is_takeover_active(device_id):
        blocked_by = "" if readiness.is_takeover_eligible else "takeover_gate"
    elif "goal_execution" in (runtime.get("blocked_execution_types") or []):
        blocked_by = "execution_runtime_blocked"
    else:
        gate = resolve_android_execution_gate_decision(
            policy_eligible=bool(readiness.is_dispatch_eligible),
            readiness_ready=bool(readiness.is_cross_device_ready),
            execution_busy=bool(runtime.get("execution_busy", False)),
            local_inference_available=bool(runtime.get("local_inference_available", False)),
            fallback_tier=runtime.get("current_fallback_tier"),
            android_capability_truth_quality=(
                str(classify_canonical_proof_input_diagnosis(runtime).get("proof_input_class") or "").strip() or None
            ),
        )
        held = gate.decision == "defer"
        if gate.decision == "deny":
            blocked_by = "execution_gate"
    unhealthy = str(runtime.get("runtime_health_status") or "").strip().lower() == "degraded"
    if blocked_by:
        state = HARD_BLOCK
    elif held or unhealthy:
        state = SOFT_DEGRADED
    else:
        state = ADMISSIBLE
    return {
        "device_id": device_id,
        "mode": mode,
        "operation_state": state,
        "blocked_by": blocked_by or None,
        "needs_person": bool(blocked_by) or held,
    }


def summarize_device_operation_state(device_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    """每台附着设备的状态,加上三个计数。单台读不到只跳过那一台。"""
    from core.attached_runtime_session_registry import list_active_sessions
    from core.unified_execution_governance import get_execution_runtime_snapshot

    if device_ids is None:
        device_ids = [entry.device_id for entry in list_active_sessions()]
    device_ids = list(dict.fromkeys(device_ids))
    runtime_by_device = {
        entry.get("device_id"): entry
        for entry in get_execution_runtime_snapshot(device_ids=device_ids).get("devices", [])
    }
    devices: List[Dict[str, Any]] = []
    for device_id in device_ids:
        try:
            devices.append(_device_state(device_id, dict(runtime_by_device.get(device_id) or {})))
        except Exception as exc:  # noqa: BLE001 — 一台设备读不到不该让整份汇总失败
            logger.warning("读不到设备 %s 的运行状态: %s", device_id, exc)
    return {
        "devices": devices,
        "hard_block_count": sum(d["operation_state"] == HARD_BLOCK for d in devices),
        "soft_degraded_count": sum(d["operation_state"] == SOFT_DEGRADED for d in devices),
        "manual_decision_count": sum(d["needs_person"] for d in devices),
    }
