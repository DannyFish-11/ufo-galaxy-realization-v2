from __future__ import annotations

from unittest.mock import patch

from core.device_operational_support import (
    OperationalSupportTier,
    classify_device_operational_support,
)
from core.unified_dispatch_readiness_gate import (
    DispatchReadinessStatus,
    evaluate_dispatch_readiness,
)


def test_operational_support_demotes_declared_non_peer_device_types():
    android = classify_device_operational_support("android")
    drone = classify_device_operational_support("drone")

    assert android.support_tier == OperationalSupportTier.near_peer_operational
    assert android.dispatch_target_capable is True
    assert drone.support_tier == OperationalSupportTier.declared_non_operational
    assert drone.dispatch_target_capable is False


def test_dispatch_readiness_blocks_unsupported_operational_device_type():
    with (
        patch(
            "core.unified_dispatch_readiness_gate._check_registration_gaps",
            return_value=[],
        ),
        patch(
            "core.unified_dispatch_readiness_gate._check_udm_registration",
            return_value={"registered": True, "online": True, "device_type": "drone"},
        ),
        patch(
            "core.unified_dispatch_readiness_gate._check_device_operational_support",
            return_value={
                "device_type": "drone",
                "support_tier": "declared_non_operational",
                "dispatch_target_capable": False,
                "reason": "Drone is declared but not an operational near-peer.",
            },
        ),
    ):
        result = evaluate_dispatch_readiness("drone-01")

    assert result.status == DispatchReadinessStatus.BLOCKED_OPERATIONAL_SUPPORT.value
    assert result.dispatch_ready is False
    assert result.operational_support_status == "declared_non_operational"
