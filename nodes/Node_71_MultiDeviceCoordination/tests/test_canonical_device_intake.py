"""
Node 71 - Canonical Device Intake and Authority Boundary Tests (PR-7)

Tests covering:
1. Node_71 can ingest/use canonical projected device views.
2. Node_71 local state does not define canonical device truth.
3. Grouping/task coordination still works after normalisation.
4. Representative local state updates remain coordination-local,
   not canonical registration mutations.
"""
import time

import pytest

from ..core.canonical_device_view_adapter import (
    CoordinationDeviceView,
    CoordinationDeviceStatus,
    adapt_registered_runtime_device,
    adapt_registered_runtime_device_dict,
    refresh_coordination_view,
)


# ---------------------------------------------------------------------------
# Minimal stand-in for RegisteredRuntimeDevice (avoids full galaxy imports)
# ---------------------------------------------------------------------------

class _FakeCapabilityProfile:
    """Minimal stand-in for RuntimeCapabilityProfile."""
    def __init__(self, names):
        self.names = list(names)


class _FakeRRD:
    """Minimal stand-in for RegisteredRuntimeDevice for unit-testing the adapter."""
    def __init__(
        self,
        device_id: str,
        device_name: str = "",
        device_type: str = "unknown",
        status: str = "offline",
        capabilities=None,
        metadata: dict = None,
    ):
        self.device_id = device_id
        self.device_name = device_name
        self.device_type = device_type
        self.status = status
        self.capabilities = capabilities or _FakeCapabilityProfile([])
        self.metadata = metadata or {}

    def to_dict(self):
        return {
            "device_id": self.device_id,
            "device_name": self.device_name,
            "device_type": self.device_type,
            "status": self.status,
            "capabilities": {"names": list(self.capabilities.names)},
            "metadata": dict(self.metadata),
        }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def online_rrd():
    """Canonical projected device view — online device."""
    return _FakeRRD(
        device_id="canonical-phone-001",
        device_name="Test Phone",
        device_type="android_phone",
        status="online",
        capabilities=_FakeCapabilityProfile(["screen", "camera"]),
        metadata={"owner": "test_user"},
    )


@pytest.fixture
def offline_rrd():
    """Canonical projected device view — offline device."""
    return _FakeRRD(
        device_id="canonical-tablet-002",
        device_name="Test Tablet",
        device_type="android_tablet",
        status="offline",
    )


@pytest.fixture
def busy_rrd():
    """Canonical projected device view — busy device."""
    return _FakeRRD(
        device_id="canonical-pc-003",
        device_name="Test PC",
        device_type="windows_desktop",
        status="busy",
        capabilities=_FakeCapabilityProfile(["keyboard", "screen"]),
    )


# ---------------------------------------------------------------------------
# 1. Canonical device view intake
# ---------------------------------------------------------------------------

class TestCanonicalDeviceViewIngestion:
    """Node_71 can ingest and use canonical projected device views."""

    def test_adapt_online_rrd_produces_available_view(self, online_rrd):
        """Adapting an online RRD should yield an AVAILABLE coordination view."""
        view = adapt_registered_runtime_device(online_rrd)
        assert isinstance(view, CoordinationDeviceView)
        assert view.device_id == "canonical-phone-001"
        assert view.device_name == "Test Phone"
        assert view.device_type == "android_phone"
        assert view.coordination_status == CoordinationDeviceStatus.AVAILABLE
        assert view.canonical_status == "online"

    def test_adapt_offline_rrd_produces_unavailable_view(self, offline_rrd):
        """Adapting an offline RRD should yield an UNAVAILABLE coordination view."""
        view = adapt_registered_runtime_device(offline_rrd)
        assert view.coordination_status == CoordinationDeviceStatus.UNAVAILABLE
        assert view.canonical_status == "offline"

    def test_adapt_busy_rrd_produces_busy_view(self, busy_rrd):
        """Adapting a busy RRD should yield a BUSY coordination view."""
        view = adapt_registered_runtime_device(busy_rrd)
        assert view.coordination_status == CoordinationDeviceStatus.BUSY
        assert view.canonical_status == "busy"

    def test_adapt_from_dict_online(self, online_rrd):
        """adapt_registered_runtime_device_dict should work from a serialised projection."""
        data = online_rrd.to_dict()
        view = adapt_registered_runtime_device_dict(data)
        assert view.device_id == "canonical-phone-001"
        assert view.coordination_status == CoordinationDeviceStatus.AVAILABLE

    def test_adapt_extracts_capabilities_from_profile(self, online_rrd):
        """Capabilities should be extracted from the canonical profile."""
        view = adapt_registered_runtime_device(online_rrd)
        assert "screen" in view.capabilities
        assert "camera" in view.capabilities

    def test_adapt_preserves_metadata(self, online_rrd):
        """Metadata from the canonical projection should be preserved."""
        view = adapt_registered_runtime_device(online_rrd)
        assert view.metadata.get("owner") == "test_user"

    def test_adapt_requires_non_empty_device_id(self):
        """adapt_registered_runtime_device must raise on missing device_id."""
        rrd = _FakeRRD(device_id="")
        with pytest.raises(ValueError, match="device_id"):
            adapt_registered_runtime_device(rrd)

    def test_adapt_dict_requires_non_empty_device_id(self):
        """adapt_registered_runtime_device_dict must raise on missing device_id."""
        with pytest.raises(ValueError, match="device_id"):
            adapt_registered_runtime_device_dict({"device_id": ""})

    def test_ingested_at_is_recent(self, online_rrd):
        """ingested_at should be set to a recent timestamp."""
        before = time.time()
        view = adapt_registered_runtime_device(online_rrd)
        after = time.time()
        assert before <= view.ingested_at <= after

    def test_refresh_coordination_view_preserves_local_state(self, online_rrd):
        """refresh_coordination_view should preserve coordination-local task state."""
        view = adapt_registered_runtime_device(online_rrd)
        view.mark_task_assigned("task-xyz")

        updated_rrd = _FakeRRD(
            device_id=online_rrd.device_id,
            device_name="Updated Phone Name",
            status="online",
        )
        refreshed = refresh_coordination_view(view, updated_rrd)

        # Canonical fields updated
        assert refreshed.device_name == "Updated Phone Name"
        # Coordination-local task state preserved
        assert refreshed.current_task_id == "task-xyz"
        assert "task-xyz" in refreshed.assigned_task_ids
        assert refreshed.coordination_status == CoordinationDeviceStatus.BUSY

    def test_coordination_view_is_available_for_task_when_online(self, online_rrd):
        """is_available_for_task() should return True for an AVAILABLE view."""
        view = adapt_registered_runtime_device(online_rrd)
        assert view.is_available_for_task() is True

    def test_coordination_view_not_available_when_offline(self, offline_rrd):
        """is_available_for_task() should return False for an UNAVAILABLE view."""
        view = adapt_registered_runtime_device(offline_rrd)
        assert view.is_available_for_task() is False


# ---------------------------------------------------------------------------
# 2. Local state does not define canonical device truth
# ---------------------------------------------------------------------------

class TestLocalStateDoesNotDefineCanonicalTruth:
    """Node_71 local state must not define canonical device truth.

    Coordination-local mutations (mark_task_assigned, mark_task_released,
    coordination_status changes) are scoped to the CoordinationDeviceView and
    must not be confused with canonical state.
    """

    def test_mark_task_assigned_sets_busy_coordination_status(self, online_rrd):
        """mark_task_assigned sets coordination_status to BUSY (local only)."""
        view = adapt_registered_runtime_device(online_rrd)
        assert view.coordination_status == CoordinationDeviceStatus.AVAILABLE
        assert view.canonical_status == "online"  # canonical unchanged

        view.mark_task_assigned("task-001")

        # Coordination status changed locally
        assert view.coordination_status == CoordinationDeviceStatus.BUSY
        # Canonical status unchanged — it reflects the RRD projection
        assert view.canonical_status == "online"

    def test_mark_task_released_restores_available_status(self, online_rrd):
        """mark_task_released restores AVAILABLE status when canonical shows online."""
        view = adapt_registered_runtime_device(online_rrd)
        view.mark_task_assigned("task-001")
        view.mark_task_released("task-001")

        assert view.coordination_status == CoordinationDeviceStatus.AVAILABLE
        assert view.current_task_id is None
        assert "task-001" not in view.assigned_task_ids

    def test_canonical_status_not_mutated_by_local_operations(self, online_rrd):
        """Canonical status field remains unchanged by any local coordination operations."""
        view = adapt_registered_runtime_device(online_rrd)
        original_canonical = view.canonical_status

        view.mark_task_assigned("task-002")
        assert view.canonical_status == original_canonical  # unchanged

        view.mark_task_released("task-002")
        assert view.canonical_status == original_canonical  # still unchanged

    def test_two_views_of_same_device_independent(self, online_rrd):
        """Two separate CoordinationDeviceViews for the same canonical device
        do not share state — each is independently scoped."""
        view_a = adapt_registered_runtime_device(online_rrd)
        view_b = adapt_registered_runtime_device(online_rrd)

        view_a.mark_task_assigned("task-a")
        assert view_b.current_task_id is None  # view_b unaffected

    def test_to_dict_excludes_canonical_write_back_intent(self, online_rrd):
        """CoordinationDeviceView.to_dict() should contain coordination fields
        and the canonical_status field (read-only) but no write authority signal."""
        view = adapt_registered_runtime_device(online_rrd)
        d = view.to_dict()
        assert "coordination_status" in d
        assert "canonical_status" in d
        # Should not contain UDM-write-back fields
        assert "udm_update" not in d
        assert "write_to_udm" not in d

    def test_group_ids_are_coordination_local(self, online_rrd):
        """Group membership is coordination-local and not part of canonical projection."""
        view = adapt_registered_runtime_device(online_rrd)
        view.group_ids.append("group-001")
        assert view.group_ids == ["group-001"]
        # Adapting the same canonical projection again yields empty group_ids
        fresh_view = adapt_registered_runtime_device(online_rrd)
        assert fresh_view.group_ids == []


# ---------------------------------------------------------------------------
# 3. Grouping and task coordination work after normalisation
# ---------------------------------------------------------------------------

class TestGroupingAndCoordinationBehavior:
    """Coordination features (grouping, task scheduling) work with canonical views."""

    def test_list_available_views_from_multiple_ingested_devices(self):
        """list_canonical_views(available_only=True) returns only schedulable devices."""
        views = {}
        for did, status in [
            ("d-001", "online"),
            ("d-002", "offline"),
            ("d-003", "busy"),
            ("d-004", "online"),
        ]:
            rrd = _FakeRRD(device_id=did, status=status)
            v = adapt_registered_runtime_device(rrd)
            views[did] = v

        available = [v for v in views.values() if v.is_available_for_task()]
        assert len(available) == 2
        assert all(v.coordination_status == CoordinationDeviceStatus.AVAILABLE for v in available)

    def test_task_assignment_and_release_cycle(self):
        """Full assignment → release cycle works correctly."""
        rrd = _FakeRRD(device_id="dev-x", status="online")
        view = adapt_registered_runtime_device(rrd)

        assert view.is_available_for_task()

        view.mark_task_assigned("task-999")
        assert not view.is_available_for_task()
        assert view.current_task_id == "task-999"

        view.mark_task_released("task-999")
        assert view.is_available_for_task()
        assert view.current_task_id is None

    def test_group_membership_tracking_in_coordination_view(self):
        """Group IDs can be added to and removed from a CoordinationDeviceView."""
        rrd = _FakeRRD(device_id="grp-dev-001", status="online")
        view = adapt_registered_runtime_device(rrd)

        view.group_ids.append("warehouse-group")
        assert "warehouse-group" in view.group_ids

        view.group_ids.remove("warehouse-group")
        assert "warehouse-group" not in view.group_ids

    def test_multiple_task_assignments_tracked(self):
        """Multiple task IDs are tracked in assigned_task_ids."""
        rrd = _FakeRRD(device_id="multi-task-dev", status="online")
        view = adapt_registered_runtime_device(rrd)

        view.mark_task_assigned("task-alpha")
        view.mark_task_assigned("task-beta")
        assert "task-alpha" in view.assigned_task_ids
        assert "task-beta" in view.assigned_task_ids

    def test_to_dict_round_trips_coordination_fields(self):
        """CoordinationDeviceView.to_dict() should contain all expected fields."""
        rrd = _FakeRRD(
            device_id="rt-dev",
            device_name="Round Trip",
            device_type="android_phone",
            status="online",
            capabilities=_FakeCapabilityProfile(["screen"]),
        )
        view = adapt_registered_runtime_device(rrd)
        # Before task assignment: AVAILABLE
        d_before = view.to_dict()
        assert d_before["device_id"] == "rt-dev"
        assert d_before["device_name"] == "Round Trip"
        assert d_before["coordination_status"] == CoordinationDeviceStatus.AVAILABLE.value

        # After task assignment: BUSY
        view.group_ids.append("grp-1")
        view.mark_task_assigned("t-1")
        d_after = view.to_dict()
        assert d_after["coordination_status"] == CoordinationDeviceStatus.BUSY.value
        assert d_after["current_task_id"] == "t-1"
        assert "grp-1" in d_after["group_ids"]


# ---------------------------------------------------------------------------
# 4. Coordination-local updates do not represent canonical registration mutations
# ---------------------------------------------------------------------------

class TestCoordinationLocalUpdateBoundary:
    """Local state updates are coordination-local, not canonical registration mutations."""

    def test_coordination_status_enum_values_are_well_defined(self):
        """CoordinationDeviceStatus has the expected values."""
        assert CoordinationDeviceStatus.AVAILABLE.value == "available"
        assert CoordinationDeviceStatus.BUSY.value == "busy"
        assert CoordinationDeviceStatus.UNAVAILABLE.value == "unavailable"

    def test_refreshed_view_from_canonical_reflects_canonical_status(self):
        """After a canonical refresh, coordination_status is re-derived from canonical."""
        rrd = _FakeRRD(device_id="refresh-dev", status="online")
        view = adapt_registered_runtime_device(rrd)
        view.mark_task_assigned("t-x")  # goes BUSY

        # Refresh with an offline canonical projection (no active task → should go UNAVAILABLE)
        offline_rrd = _FakeRRD(device_id="refresh-dev", status="offline")
        # mark_task_released first to simulate task completion
        view.mark_task_released("t-x")
        refreshed = refresh_coordination_view(view, offline_rrd)
        # canonical says offline → UNAVAILABLE
        assert refreshed.coordination_status == CoordinationDeviceStatus.UNAVAILABLE
        assert refreshed.canonical_status == "offline"

    def test_coordination_view_does_not_expose_udm_write_methods(self):
        """CoordinationDeviceView must not have UDM write methods."""
        rrd = _FakeRRD(device_id="check-dev", status="online")
        view = adapt_registered_runtime_device(rrd)
        # These would imply canonical authority — must not exist on the view
        assert not hasattr(view, "save_to_udm")
        assert not hasattr(view, "push_to_registry")
        assert not hasattr(view, "register_with_udm")
        assert not hasattr(view, "canonical_update")

    def test_idle_canonical_status_maps_to_available(self):
        """'idle' canonical status should map to AVAILABLE coordination status."""
        rrd = _FakeRRD(device_id="idle-dev", status="idle")
        view = adapt_registered_runtime_device(rrd)
        assert view.coordination_status == CoordinationDeviceStatus.AVAILABLE

    def test_maintenance_canonical_status_maps_to_unavailable(self):
        """'maintenance' canonical status should map to UNAVAILABLE coordination status."""
        rrd = _FakeRRD(device_id="maint-dev", status="maintenance")
        view = adapt_registered_runtime_device(rrd)
        assert view.coordination_status == CoordinationDeviceStatus.UNAVAILABLE

    def test_error_canonical_status_maps_to_unavailable(self):
        """'error' canonical status should map to UNAVAILABLE coordination status."""
        rrd = _FakeRRD(device_id="err-dev", status="error")
        view = adapt_registered_runtime_device(rrd)
        assert view.coordination_status == CoordinationDeviceStatus.UNAVAILABLE

    def test_unknown_canonical_status_maps_to_unavailable(self):
        """Unknown canonical status should map to UNAVAILABLE (safe default)."""
        rrd = _FakeRRD(device_id="unk-dev", status="some_unknown_status")
        view = adapt_registered_runtime_device(rrd)
        assert view.coordination_status == CoordinationDeviceStatus.UNAVAILABLE
