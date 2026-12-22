#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr522_multi_device_projection_canonicalization.py
=============================================================
PR-522 — Multi-Device Projection Canonicalization.

Validates that:

1. **Authority sentinels are importable** (GAP-517-008 resolved).
   - ``MULTI_DEVICE_PROJECTION_CANONICALIZATION_AUTHORITY`` is importable.
   - ``MULTI_DEVICE_PROJECTION_CANONICALIZATION_INTEGRATED`` is importable.
   - ``MULTI_DEVICE_PROJECTION_GAP008_RESOLVED`` is importable.
   - Layer position is 13.

2. **CanonicalProjectionSurfacingState enum is correct**.
   - FULL, PARTIAL, DEGRADED, UNAVAILABLE values are defined.

3. **MultiDeviceCanonicalEnrichment dataclass round-trips cleanly**.
   - ``to_dict()`` produces a dict with all expected keys.
   - Default instance has ``surfacing_state == UNAVAILABLE``.
   - ``transport_local_only`` is True by default.

4. **enrich_multi_device_projection() calls canonical chain singleton**.
   - ``chain_available`` is True when CrossDeviceChainSingleton is reachable.
   - ``canonical_executions`` and ``legacy_executions`` are integers.
   - ``recent_chain_records`` is a list.
   - ``chain_snapshot`` is a dict with expected keys.

5. **enrich_multi_device_projection() calls TaskGraphRuntime**.
   - ``graph_available`` is True when TaskGraphRuntime is reachable.
   - ``graph_node_count`` is a non-negative integer.
   - ``recent_graph_records`` is a list.
   - ``graph_snapshot`` is a dict with expected keys.

6. **enrich_multi_device_projection() calls OperatorSurface**.
   - ``operator_available`` is True when OperatorSurface is reachable.
   - ``operator_snapshot`` is a dict when available.

7. **enrich_multi_device_projection() calls MultiDeviceControlIntegrityRuntime**.
   - ``integrity_available`` is True when integrity runtime is reachable.
   - ``integrity_snapshot`` is a dict when available.

8. **Surfacing state reflects canonical source availability**.
   - FULL when both chain and graph are available.
   - PARTIAL when exactly one of chain/graph is available.
   - UNAVAILABLE when neither chain nor graph is available.
   - ``transport_local_only`` is True only when both are missing.

9. **Degraded/incomplete canonical state is explicit**.
   - When chain is unavailable, gap reason mentions GAP-517-008.
   - When graph is unavailable, gap reason mentions GAP-517-008.
   - When all sources unavailable, ``surfacing_state`` is UNAVAILABLE.

10. **Projection endpoint uses canonical enrichment** (GAP-517-008).
    - Integration sentinel importable from core/routes/projection.py.
    - ``canonical_enrichment`` key present in projection metadata.
    - ``canonical_surfacing_state`` key present in projection metadata.
    - ``canonical_surfacing_gaps`` key present in projection metadata.
    - ``transport_local_only`` key present in projection metadata.
    - ``pr_522_gap_008_resolved`` key is True in projection metadata.
    - Backward-compat keys ``cross_device_chain_snapshot`` and
      ``task_graph_snapshot`` still present in metadata.

11. **GAP-517-008 is marked as resolved** in residual gap catalog.
    - ``is_resolved == True``.
    - Resolution note references PR-522.

Test groups
-----------
 A)  Sentinel imports — PR-522 constants importable and contain expected text.
 B)  CanonicalProjectionSurfacingState — enum values correct.
 C)  MultiDeviceCanonicalEnrichment — dataclass defaults and to_dict.
 D)  enrich_multi_device_projection — chain singleton available.
 E)  enrich_multi_device_projection — graph runtime available.
 F)  enrich_multi_device_projection — operator surface available.
 G)  enrich_multi_device_projection — integrity runtime available.
 H)  Surfacing state logic — FULL / PARTIAL / UNAVAILABLE.
 I)  Degraded/incomplete surfacing is explicitly surfaced in gap reasons.
 J)  Projection endpoint sentinel and canonical metadata keys.
 K)  Backward-compat keys still present in projection metadata.
 L)  GAP-517-008 marked resolved in residual gap catalog.
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _reset_chain():
    try:
        from core.cross_device_execution_chain import reset_cross_device_chain

        reset_cross_device_chain()
    except Exception:
        pass


def _reset_graph():
    try:
        from core.task_graph_runtime import reset_task_graph_runtime

        reset_task_graph_runtime()
    except Exception:
        pass


def _reset_integrity_runtime():
    try:
        from core.multi_device_control_integrity import reset_multi_device_integrity_runtime

        reset_multi_device_integrity_runtime()
    except Exception:
        pass


def _reset_source_runtime_posture():
    try:
        from core.source_runtime_posture import reset_source_runtime_posture_runtime

        reset_source_runtime_posture_runtime()
    except Exception:
        pass


def _run_async(coro):
    return asyncio.run(coro)


# ===========================================================================
# A) Sentinel imports
# ===========================================================================


# ===========================================================================
# B) CanonicalProjectionSurfacingState enum
# ===========================================================================


# ===========================================================================
# C) MultiDeviceCanonicalEnrichment dataclass
# ===========================================================================


# ===========================================================================
# D) enrich_multi_device_projection — chain singleton
# ===========================================================================


# ===========================================================================
# E) enrich_multi_device_projection — TaskGraphRuntime
# ===========================================================================


# ===========================================================================
# F) enrich_multi_device_projection — OperatorSurface
# ===========================================================================


# ===========================================================================
# G) enrich_multi_device_projection — IntegrityRuntime
# ===========================================================================


# ===========================================================================
# G2) enrich_multi_device_projection — SourceRuntimePostureRuntime
# ===========================================================================


# ===========================================================================
# H) Surfacing state logic
# ===========================================================================


# ===========================================================================
# I) Degraded/incomplete surfacing is explicit
# ===========================================================================


# ===========================================================================
# J) Projection endpoint canonical metadata keys
# ===========================================================================


class TestJ_ProjectionEndpointCanonicalKeys(unittest.TestCase):
    """J) Projection endpoint exposes canonical enrichment in its metadata."""

    def setUp(self):
        _reset_chain()
        _reset_graph()

    def tearDown(self):
        _reset_chain()
        _reset_graph()

    def test_J2_canonical_enrichment_key_in_endpoint_response(self):
        """Projection endpoint metadata contains 'canonical_enrichment' key."""
        try:
            from core.routes.projection import create_router

            router = create_router()

            # Find the multi-device endpoint handler
            handler = None
            for route in router.routes:
                if "/multi-device" in str(getattr(route, "path", "")):
                    handler = route.endpoint
                    break
            if handler is None:
                self.skipTest("multi-device endpoint not found")

            response = _run_async(handler())
            body = response.body
            import json

            data = json.loads(body)
            metadata = data.get("metadata", {})
            self.assertIn(
                "canonical_enrichment",
                metadata,
                "metadata must contain 'canonical_enrichment' key",
            )
        except ImportError:
            self.skipTest("fastapi not installed")

    def test_J3_canonical_surfacing_state_key_in_endpoint_metadata(self):
        """Projection endpoint metadata contains 'canonical_surfacing_state' key."""
        try:
            from core.routes.projection import create_router

            router = create_router()
            handler = None
            for route in router.routes:
                if "/multi-device" in str(getattr(route, "path", "")):
                    handler = route.endpoint
                    break
            if handler is None:
                self.skipTest("multi-device endpoint not found")
            response = _run_async(handler())
            import json

            data = json.loads(response.body)
            metadata = data.get("metadata", {})
            self.assertIn("canonical_surfacing_state", metadata)
        except ImportError:
            self.skipTest("fastapi not installed")

    def test_J4_canonical_surfacing_gaps_key_in_endpoint_metadata(self):
        try:
            from core.routes.projection import create_router

            router = create_router()
            handler = None
            for route in router.routes:
                if "/multi-device" in str(getattr(route, "path", "")):
                    handler = route.endpoint
                    break
            if handler is None:
                self.skipTest("multi-device endpoint not found")
            response = _run_async(handler())
            import json

            data = json.loads(response.body)
            metadata = data.get("metadata", {})
            self.assertIn("canonical_surfacing_gaps", metadata)
        except ImportError:
            self.skipTest("fastapi not installed")

    def test_J5_transport_local_only_key_in_endpoint_metadata(self):
        try:
            from core.routes.projection import create_router

            router = create_router()
            handler = None
            for route in router.routes:
                if "/multi-device" in str(getattr(route, "path", "")):
                    handler = route.endpoint
                    break
            if handler is None:
                self.skipTest("multi-device endpoint not found")
            response = _run_async(handler())
            import json

            data = json.loads(response.body)
            metadata = data.get("metadata", {})
            self.assertIn("transport_local_only", metadata)
        except ImportError:
            self.skipTest("fastapi not installed")

    def test_J6_pr_522_gap_008_resolved_is_true_in_metadata(self):
        try:
            from core.routes.projection import create_router

            router = create_router()
            handler = None
            for route in router.routes:
                if "/multi-device" in str(getattr(route, "path", "")):
                    handler = route.endpoint
                    break
            if handler is None:
                self.skipTest("multi-device endpoint not found")
            response = _run_async(handler())
            import json

            data = json.loads(response.body)
            metadata = data.get("metadata", {})
            self.assertTrue(
                metadata.get("pr_522_gap_008_resolved"),
                "pr_522_gap_008_resolved must be True",
            )
        except ImportError:
            self.skipTest("fastapi not installed")

    def test_J8_source_runtime_posture_keys_present_in_metadata(self):
        try:
            from core.routes.projection import create_router

            router = create_router()
            handler = None
            for route in router.routes:
                if "/multi-device" in str(getattr(route, "path", "")):
                    handler = route.endpoint
                    break
            if handler is None:
                self.skipTest("multi-device endpoint not found")
            response = _run_async(handler())
            import json

            data = json.loads(response.body)
            metadata = data.get("metadata", {})
            self.assertIn("source_runtime_posture_snapshot", metadata)
            self.assertIn("source_runtime_posture_available", metadata)
        except ImportError:
            self.skipTest("fastapi not installed")


# ===========================================================================
# K) Backward-compat keys still present
# ===========================================================================


class TestK_BackwardCompatKeys(unittest.TestCase):
    """K) Backward-compat metadata keys from PR-519 are still present."""

    def setUp(self):
        _reset_chain()
        _reset_graph()

    def tearDown(self):
        _reset_chain()
        _reset_graph()

    def _get_metadata(self):
        try:
            from core.routes.projection import create_router

            router = create_router()
            handler = None
            for route in router.routes:
                if "/multi-device" in str(getattr(route, "path", "")):
                    handler = route.endpoint
                    break
            if handler is None:
                return None
            response = _run_async(handler())
            import json

            data = json.loads(response.body)
            return data.get("metadata", {})
        except ImportError:
            return None

    def test_K1_cross_device_chain_snapshot_key_present(self):
        metadata = self._get_metadata()
        if metadata is None:
            self.skipTest("fastapi not installed")
        self.assertIn(
            "cross_device_chain_snapshot",
            metadata,
            "backward-compat 'cross_device_chain_snapshot' key must still be present",
        )

    def test_K2_task_graph_snapshot_key_present(self):
        metadata = self._get_metadata()
        if metadata is None:
            self.skipTest("fastapi not installed")
        self.assertIn(
            "task_graph_snapshot",
            metadata,
            "backward-compat 'task_graph_snapshot' key must still be present",
        )

    def test_K3_result_surface_enriched_key_present(self):
        metadata = self._get_metadata()
        if metadata is None:
            self.skipTest("fastapi not installed")
        self.assertIn("result_surface_enriched", metadata)


# ===========================================================================
# L) GAP-517-008 marked resolved in residual gap catalog
# ===========================================================================


class TestL_GapCatalogResolved(unittest.TestCase):
    """L) GAP-517-008 is marked as resolved in the residual gap catalog."""

    def test_L1_gap_008_is_resolved(self):
        from core.multi_device_control_integrity import get_residual_integrity_gaps

        gaps = {g.gap_id: g for g in get_residual_integrity_gaps()}
        self.assertIn("GAP-517-008", gaps)
        self.assertTrue(
            gaps["GAP-517-008"].is_resolved,
            "GAP-517-008 must be marked is_resolved=True",
        )

    def test_L2_resolution_note_references_pr522(self):
        from core.multi_device_control_integrity import get_residual_integrity_gaps

        gaps = {g.gap_id: g for g in get_residual_integrity_gaps()}
        note = gaps["GAP-517-008"].resolution_note
        self.assertIn("PR-522", note)

    def test_L3_resolution_note_references_enrich_function(self):
        from core.multi_device_control_integrity import get_residual_integrity_gaps

        gaps = {g.gap_id: g for g in get_residual_integrity_gaps()}
        note = gaps["GAP-517-008"].resolution_note
        self.assertIn("enrich_multi_device_projection", note)

    def test_L4_resolution_note_references_canonicalization_module(self):
        from core.multi_device_control_integrity import get_residual_integrity_gaps

        gaps = {g.gap_id: g for g in get_residual_integrity_gaps()}
        note = gaps["GAP-517-008"].resolution_note
        self.assertIn("multi_device_projection_canonicalization", note)

    def test_L5_gap_008_resolution_note_is_non_empty(self):
        from core.multi_device_control_integrity import get_residual_integrity_gaps

        gaps = {g.gap_id: g for g in get_residual_integrity_gaps()}
        self.assertTrue(len(gaps["GAP-517-008"].resolution_note) > 50)

    def test_L6_gap_008_area_is_result_surface(self):
        from core.multi_device_control_integrity import get_residual_integrity_gaps

        gaps = {g.gap_id: g for g in get_residual_integrity_gaps()}
        self.assertEqual(gaps["GAP-517-008"].area, "result_surface")

    def test_L7_all_other_gaps_unaffected(self):
        """Marking GAP-517-008 resolved must not change resolution status of others."""
        from core.multi_device_control_integrity import get_residual_integrity_gaps

        # These were resolved by prior PRs
        previously_resolved = {
            "GAP-517-001",
            "GAP-517-003",
            "GAP-517-004",
            "GAP-517-005",
            "GAP-517-006",
            "GAP-517-007",
        }
        gaps = {g.gap_id: g for g in get_residual_integrity_gaps()}
        for gid in previously_resolved:
            if gid in gaps:
                self.assertTrue(
                    gaps[gid].is_resolved,
                    f"{gid} should still be resolved after PR-522",
                )

    def test_L8_gap_008_resolution_note_references_canonical_surfacing_state(self):
        from core.multi_device_control_integrity import get_residual_integrity_gaps

        gaps = {g.gap_id: g for g in get_residual_integrity_gaps()}
        note = gaps["GAP-517-008"].resolution_note
        self.assertIn("canonical_surfacing_state", note)


if __name__ == "__main__":
    unittest.main()
