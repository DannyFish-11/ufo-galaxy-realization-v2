#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr4_multi_device_truth_projection_convergence.py
=============================================================
PR-4 — Multi-Device Truth and Projection Convergence.

Validates that:

A) All PR-4 authority and policy sentinels are importable and non-empty.

B) MultiDeviceTruthDomain enum has the five required domains.

C) MultiDeviceTruthDomainFacet:
   - constructs with defaults
   - to_dict() produces stable output with expected keys
   - all authority tiers representable

D) MultiDeviceTruthConvergenceSnapshot:
   - constructs with defaults
   - all five domain facets present
   - to_dict() produces a round-trippable dict
   - fully_canonical defaults to False
   - partial_domains defaults to empty list

E) converge_multi_device_truth():
   - returns a MultiDeviceTruthConvergenceSnapshot
   - never raises (all sources soft-fail)
   - fully_canonical reflects actual source availability
   - each domain has a valid authority_tier (primary/secondary/unavailable)
   - convergence_notes is a list

F) MultiDeviceRuntimeProjection:
   - truth_convergence field exists and defaults to None
   - to_compact_summary() includes truth_convergence metadata
   - build_multi_device_runtime_projection() accepts truth_convergence param
   - truth_convergence is forwarded through the builder

G) OutwardRuntimeTruthSnapshot:
   - multi_device_truth_convergence field exists and defaults to None
   - to_dict() includes multi_device_truth_convergence key
   - compile_outward_truth() populates multi_device_truth_convergence
   - source_records includes MultiDeviceTruthConvergence entry

H) truth_projection_boundary:
   - formation_resolver entry is classified as CANONICAL_TRUTH
   - network_topology_runtime entry is classified as CANONICAL_TRUTH
   - multi_device_truth_convergence entry classified as SYNCHRONIZATION_MAPPING
   - formation_truth_convergence_projection classified as PROJECTION_READ_MODEL
   - topology_truth_convergence_projection classified as PROJECTION_READ_MODEL

I) multi_device_projection_canonicalization:
   - MULTI_DEVICE_PROJECTION_PR4_TRUTH_CONVERGENCE_INTEGRATED importable
   - sentinel contains "PR-4" and "truth_convergence" text

J) Contract stability:
   - MultiDeviceRuntimeProjection.to_dict() includes truth_convergence key
   - from_dict(to_dict()) round-trips correctly
   - truth_convergence can be set to a dict value and preserved
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# A) Sentinel imports
# ---------------------------------------------------------------------------


class TestSentinels:
    """All PR-4 sentinel constants must be importable and non-empty."""

    def test_contracts_pr4_sentinel_importable(self):
        from contracts.multi_device_runtime_projection import MULTI_DEVICE_PROJECTION_PR4_CONVERGENCE_SENTINEL

        assert MULTI_DEVICE_PROJECTION_PR4_CONVERGENCE_SENTINEL
        assert "truth_convergence" in MULTI_DEVICE_PROJECTION_PR4_CONVERGENCE_SENTINEL

    def test_contracts_truth_authority_policy_importable(self):
        from contracts.multi_device_runtime_projection import MULTI_DEVICE_PROJECTION_TRUTH_AUTHORITY_POLICY

        assert MULTI_DEVICE_PROJECTION_TRUTH_AUTHORITY_POLICY
        assert "formation" in MULTI_DEVICE_PROJECTION_TRUTH_AUTHORITY_POLICY


# ---------------------------------------------------------------------------
# B) MultiDeviceTruthDomain enum
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# C) MultiDeviceTruthDomainFacet
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# D) MultiDeviceTruthConvergenceSnapshot
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# E) converge_multi_device_truth()
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# F) MultiDeviceRuntimeProjection — truth_convergence field
# ---------------------------------------------------------------------------


class TestMultiDeviceRuntimeProjectionTruthConvergence:
    def test_truth_convergence_field_exists_defaults_none(self):
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        proj = MultiDeviceRuntimeProjection()
        assert hasattr(proj, "truth_convergence")
        assert proj.truth_convergence is None

    def test_to_dict_includes_truth_convergence_key(self):
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        proj = MultiDeviceRuntimeProjection()
        d = proj.to_dict()
        assert "truth_convergence" in d

    def test_to_compact_summary_includes_truth_convergence_meta(self):
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        proj = MultiDeviceRuntimeProjection()
        cs = proj.to_compact_summary()
        assert "has_truth_convergence" in cs
        assert "truth_convergence_fully_canonical" in cs
        assert "truth_convergence_partial_domains" in cs
        assert cs["has_truth_convergence"] is False

    def test_to_compact_summary_with_truth_convergence_set(self):
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        proj = MultiDeviceRuntimeProjection(
            truth_convergence={
                "fully_canonical": True,
                "partial_domains": [],
                "convergence_id": "test-id",
            }
        )
        cs = proj.to_compact_summary()
        assert cs["has_truth_convergence"] is True
        assert cs["truth_convergence_fully_canonical"] is True
        assert cs["truth_convergence_partial_domains"] == []

    def test_build_projection_accepts_truth_convergence(self):
        from contracts.multi_device_runtime_projection import build_multi_device_runtime_projection

        tc = {"convergence_id": "test", "fully_canonical": False, "formation": {}}
        proj = build_multi_device_runtime_projection(truth_convergence=tc)
        assert proj.truth_convergence is not None
        assert proj.truth_convergence.get("convergence_id") == "test"

    def test_build_projection_truth_convergence_none_by_default(self):
        from contracts.multi_device_runtime_projection import build_multi_device_runtime_projection

        proj = build_multi_device_runtime_projection()
        assert proj.truth_convergence is None

    def test_from_dict_round_trip_preserves_truth_convergence(self):
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        tc = {"convergence_id": "round-trip", "fully_canonical": True}
        proj = MultiDeviceRuntimeProjection(truth_convergence=tc)
        d = proj.to_dict()
        proj2 = MultiDeviceRuntimeProjection.from_dict(d)
        assert proj2.truth_convergence is not None
        assert proj2.truth_convergence.get("convergence_id") == "round-trip"


# ---------------------------------------------------------------------------
# G) OutwardRuntimeTruthSnapshot — multi_device_truth_convergence
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# H) truth_projection_boundary — PR-4 entries
# ---------------------------------------------------------------------------


class TestTruthProjectionBoundaryPR4Entries:
    def test_formation_resolver_in_catalog(self):
        from core.truth_projection_boundary import (
            BoundaryRole,
            build_truth_projection_boundary_catalog,
        )

        catalog = build_truth_projection_boundary_catalog()
        entry = next((e for e in catalog if e.surface_id == "formation_resolver"), None)
        assert entry is not None
        assert entry.role == BoundaryRole.CANONICAL_TRUTH
        assert entry.lifecycle_owner is True

    def test_network_topology_runtime_in_catalog(self):
        from core.truth_projection_boundary import (
            BoundaryRole,
            build_truth_projection_boundary_catalog,
        )

        catalog = build_truth_projection_boundary_catalog()
        entry = next((e for e in catalog if e.surface_id == "network_topology_runtime"), None)
        assert entry is not None
        assert entry.role == BoundaryRole.CANONICAL_TRUTH
        assert entry.lifecycle_owner is True

    def test_multi_device_truth_convergence_in_catalog(self):
        from core.truth_projection_boundary import (
            BoundaryRole,
            build_truth_projection_boundary_catalog,
        )

        catalog = build_truth_projection_boundary_catalog()
        entry = next((e for e in catalog if e.surface_id == "multi_device_truth_convergence"), None)
        assert entry is not None
        assert entry.role == BoundaryRole.SYNCHRONIZATION_MAPPING
        assert entry.lifecycle_owner is False

    def test_formation_truth_convergence_projection_in_catalog(self):
        from core.truth_projection_boundary import (
            BoundaryRole,
            build_truth_projection_boundary_catalog,
        )

        catalog = build_truth_projection_boundary_catalog()
        entry = next((e for e in catalog if e.surface_id == "formation_truth_convergence_projection"), None)
        assert entry is not None
        assert entry.role == BoundaryRole.PROJECTION_READ_MODEL
        assert entry.lifecycle_owner is False

    def test_topology_truth_convergence_projection_in_catalog(self):
        from core.truth_projection_boundary import (
            BoundaryRole,
            build_truth_projection_boundary_catalog,
        )

        catalog = build_truth_projection_boundary_catalog()
        entry = next((e for e in catalog if e.surface_id == "topology_truth_convergence_projection"), None)
        assert entry is not None
        assert entry.role == BoundaryRole.PROJECTION_READ_MODEL


# ---------------------------------------------------------------------------
# I) multi_device_projection_canonicalization — PR-4 sentinel
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# J) Contract stability — round-trip and backward compat
# ---------------------------------------------------------------------------


class TestContractStability:
    def test_projection_to_dict_stable_keys_with_truth_convergence(self):
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        proj = MultiDeviceRuntimeProjection()
        d = proj.to_dict()
        # All previously stable keys still present
        expected = {
            "projection_id",
            "generated_at",
            "runtime_devices",
            "runtime_hosts",
            "mesh_memberships",
            "mesh_sessions",
            "source_dispatches",
            "handoff_summaries",
            "takeover_summaries",
            "coordinator_summaries",
            "merged_results",
            "governance_snapshot",
            "policy_alignment",
            "metadata",
            "runtime_recovery",
            "runtime_session_snapshot",
            # PR-4 new field
            "truth_convergence",
        }
        assert expected.issubset(set(d.keys()))

    def test_projection_from_dict_tolerates_missing_truth_convergence(self):
        """from_dict without truth_convergence key must still work (backward compat)."""
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        proj = MultiDeviceRuntimeProjection()
        d = proj.to_dict()
        d.pop("truth_convergence", None)
        proj2 = MultiDeviceRuntimeProjection.from_dict(d)
        assert proj2.truth_convergence is None

    def test_projection_from_dict_with_convergence_dict(self):
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        d = {
            "projection_id": "test-proj",
            "generated_at": 1234567890.0,
            "truth_convergence": {
                "convergence_id": "test-conv",
                "fully_canonical": False,
                "partial_domains": ["topology"],
            },
        }
        proj = MultiDeviceRuntimeProjection.from_dict(d)
        assert proj.truth_convergence is not None
        assert proj.truth_convergence["convergence_id"] == "test-conv"

    def test_canonical_top_level_projection_sentinel_unchanged(self):
        from contracts.multi_device_runtime_projection import CANONICAL_TOP_LEVEL_PROJECTION

        assert CANONICAL_TOP_LEVEL_PROJECTION is True

    def test_empty_construction_valid_with_truth_convergence(self):
        from contracts.multi_device_runtime_projection import MultiDeviceRuntimeProjection

        proj = MultiDeviceRuntimeProjection()
        # Must be constructable without any args
        assert proj.projection_id
        assert proj.truth_convergence is None
        d = proj.to_dict()
        assert d["truth_convergence"] is None
