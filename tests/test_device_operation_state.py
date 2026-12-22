"""设备运行状态计数,以及它对「隔离设备 / 暂停参与」这类人工操作可用性的影响。

这组计数取代了原来的治理快照。它一旦恒为 0,重试 / 恢复类操作就会永远灰着,所以在这里守住。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import core.android_mode_gate_policy as gate
import core.device_operation_state as dos
import core.unified_execution_governance as governance


@pytest.fixture()
def device(monkeypatch):
    """一台可调的设备;默认:跨设备模式、一切正常。"""
    cfg = SimpleNamespace(mode="cross_device", decision="allow", runtime={}, takeover=False, takeover_ok=True)
    monkeypatch.setattr(gate, "build_mode_state_for_device", lambda _d: SimpleNamespace(mode=cfg.mode))
    monkeypatch.setattr(
        gate,
        "evaluate_android_mode_readiness",
        lambda _d: SimpleNamespace(
            is_dispatch_eligible=True, is_cross_device_ready=True, is_takeover_eligible=cfg.takeover_ok
        ),
    )
    monkeypatch.setattr(
        gate, "resolve_android_execution_gate_decision", lambda **_kw: SimpleNamespace(decision=cfg.decision)
    )
    monkeypatch.setattr(governance, "is_takeover_active", lambda _d: cfg.takeover)
    monkeypatch.setattr(
        governance,
        "get_execution_runtime_snapshot",
        lambda device_ids: {"devices": [{"device_id": d, **cfg.runtime} for d in device_ids]},
    )
    return cfg


def _one() -> dict:
    return dos.summarize_device_operation_state(["phone"])


def test_a_healthy_device_counts_as_nothing(device):
    out = _one()
    assert out["devices"][0]["operation_state"] == dos.ADMISSIBLE
    assert (out["hard_block_count"], out["soft_degraded_count"], out["manual_decision_count"]) == (0, 0, 0)


def test_a_denied_device_is_blocked_and_needs_a_person(device):
    device.decision = "deny"
    out = _one()
    assert out["devices"][0]["blocked_by"] == "execution_gate"
    assert (out["hard_block_count"], out["manual_decision_count"]) == (1, 1)


def test_a_busy_or_sick_device_is_only_degraded(device):
    device.decision = "defer"
    assert _one()["soft_degraded_count"] == 1
    device.decision, device.runtime = "allow", {"runtime_health_status": "degraded"}
    out = _one()
    assert (out["soft_degraded_count"], out["manual_decision_count"]) == (1, 0)


def test_a_device_doing_its_own_work_is_not_blocked(device):
    device.mode, device.decision = "local", "deny"
    assert _one()["devices"][0]["operation_state"] == dos.ADMISSIBLE


def test_a_device_blocked_mid_takeover_says_so(device):
    device.takeover, device.takeover_ok = True, False
    assert _one()["devices"][0]["blocked_by"] == "takeover_gate"


def test_one_unreadable_device_does_not_hide_the_others(device, monkeypatch):
    def boom(device_id):
        if device_id == "bad":
            raise RuntimeError("读不到")
        return SimpleNamespace(mode="cross_device")

    monkeypatch.setattr(gate, "build_mode_state_for_device", boom)
    out = dos.summarize_device_operation_state(["bad", "phone"])
    assert [d["device_id"] for d in out["devices"]] == ["phone"]


@pytest.mark.parametrize("online, blocked", [(0, 0), (1, 0), (1, 1)])
def test_isolating_needs_an_online_device_and_an_approval(online, blocked):
    from core.operator_surface import OperatorSnapshot, OperatorSurface

    snap = OperatorSnapshot()
    snap.online_device_count = online
    snap.device_operation_state = {"hard_block_count": blocked}
    actions = OperatorSurface()._build_operator_action_availability(snap)
    text = str(actions)
    for kind in ("isolate_device", "suspend_participant"):
        item = actions[kind] if kind in actions else actions["actions"][kind]
        assert item["available"] is bool(online), text
        assert item["control_mode"] == "approval_gated"
    item = actions["trigger_recovery"] if "trigger_recovery" in actions else actions["actions"]["trigger_recovery"]
    assert item["available"] is bool(blocked)
