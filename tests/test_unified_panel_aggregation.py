"""
tests/test_unified_panel_aggregation.py
=========================================
PR-1: Unified Runtime Surface & Panel Aggregation — test suite.

Validates:
1. UnifiedPanelPayload structure and required fields.
2. UnifiedPanelAggregationService builds from canonical source singletons.
3. Android truth participates where supported by real current code paths.
4. Clients can consume one aggregated payload instead of fan-out reads.
5. Regression safety: removing upstream source wiring is detectable.
6. GET /api/v1/panel/unified endpoint returns valid structure.
"""

from __future__ import annotations

import unittest

# ---------------------------------------------------------------------------
# A. Payload model — structure & serialisation
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# B. Service — canonical source wiring
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# C. Android truth participation
# ---------------------------------------------------------------------------


class TestAndroidTruthParticipation(unittest.TestCase):
    """Android-derived state must participate in the unified payload."""

    def test_C05_android_store_authority_sentinel_present(self):
        """ANDROID_DEVICE_STATE_STORE_AUTHORITY must be importable and non-empty."""
        from core.android_device_state_store import ANDROID_DEVICE_STATE_STORE_AUTHORITY

        self.assertIsInstance(ANDROID_DEVICE_STATE_STORE_AUTHORITY, str)
        self.assertGreater(len(ANDROID_DEVICE_STATE_STORE_AUTHORITY), 10)


# ---------------------------------------------------------------------------
# D. Fan-out replacement — single-endpoint completeness
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# E. Regression detection — upstream source wiring
# ---------------------------------------------------------------------------


class TestRegressionSafety(unittest.TestCase):
    """Removing upstream source wiring must be detectable by these tests."""

    def test_E01_operator_surface_module_is_importable(self):
        """Regression: OperatorSurface must remain importable (source 1 of 5)."""
        from core.operator_surface import (  # noqa: F401
            OPERATOR_SURFACE_AUTHORITY,
            OperatorSnapshot,
            get_operator_surface,
        )

    def test_E02_android_store_module_is_importable(self):
        """Regression: android_device_state_store must remain importable (source 2 of 5)."""
        from core.android_device_state_store import (  # noqa: F401
            ANDROID_DEVICE_STATE_STORE_AUTHORITY,
            get_device_ecosystem_summary,
            list_device_state_snapshots,
        )

    def test_E03_surface_selector_module_is_importable(self):
        """Regression: SurfaceSelector must remain importable (source 3 of 5)."""
        from core.generative_ui.surface_selector import SurfaceSelector  # noqa: F401
        from core.generative_ui.widget_schema import SurfaceSpec, SurfaceType  # noqa: F401

    def test_E04_operator_snapshot_has_android_ecosystem_field(self):
        """Regression: OperatorSnapshot.android_ecosystem must exist (feeds android section)."""
        from core.operator_surface import OperatorSnapshot

        snap = OperatorSnapshot()
        self.assertTrue(hasattr(snap, "android_ecosystem"))

    def test_E05_operator_snapshot_has_manifestation_fields(self):
        """Regression: shell/presence fields must exist in OperatorSnapshot."""
        from core.operator_surface import OperatorSnapshot

        snap = OperatorSnapshot()
        self.assertTrue(hasattr(snap, "desktop_shell_state"))
        self.assertTrue(hasattr(snap, "presence_tristate"))
        self.assertTrue(hasattr(snap, "manifestation_summary"))

    def test_E08_android_ecosystem_whitelist_parity(self):
        """Regression: the whitelist used here must match ANDROID_ECOSYSTEM_SNAPSHOT_KEYS."""
        from core.operator_surface import ANDROID_ECOSYSTEM_SNAPSHOT_KEYS

        expected = {
            "total_devices_with_snapshot",
            "local_ai_ready_count",
            "model_ready_count",
            "accessibility_ready_count",
            "overlay_ready_count",
            "local_loop_ready_count",
            "pending_first_download_count",
        }
        self.assertEqual(ANDROID_ECOSYSTEM_SNAPSHOT_KEYS, expected)

    def test_E09_panel_route_module_is_importable(self):
        """Regression: panel route module must be importable and router factory present."""
        from core.routes.panel import PANEL_ROUTES_AUTHORITY, create_router  # noqa: F401


# ---------------------------------------------------------------------------
# F. API route — GET /api/v1/panel/unified
# ---------------------------------------------------------------------------


class TestPanelUnifiedRoute(unittest.IsolatedAsyncioTestCase):
    """GET /api/v1/panel/unified must return a valid unified payload."""

    async def _client(self):
        """Return an httpx AsyncClient against a minimal FastAPI app."""
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from core.routes.panel import create_router

        app = FastAPI()
        app.include_router(create_router())
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def test_F02_response_is_valid_json(self):
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        data = resp.json()
        self.assertIsInstance(data, dict)


# ---------------------------------------------------------------------------
# G. Singleton management
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    unittest.main()
