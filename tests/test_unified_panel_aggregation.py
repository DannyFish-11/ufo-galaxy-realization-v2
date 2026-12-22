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

import time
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

    async def test_F01_endpoint_returns_200(self):
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        self.assertEqual(resp.status_code, 200)

    async def test_F02_response_is_valid_json(self):
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        data = resp.json()
        self.assertIsInstance(data, dict)

    async def test_F03_response_has_payload_id(self):
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        data = resp.json()
        self.assertIn("payload_id", data)
        self.assertTrue(data["payload_id"].startswith("panel_"))

    async def test_F04_response_has_schema_version(self):
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        data = resp.json()
        self.assertEqual(data.get("schema_version"), "1.0")

    async def test_F05_response_has_all_section_families(self):
        """Response must include at least one key from each state family."""
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        data = resp.json()
        families = {
            "operator": "active_task_count",
            "shell_presence": "desktop_shell_state",
            "continuum": "tri_state_phase",
            "android": "android_ecosystem",
            "readiness": "readiness_verdict",
            "surface": "active_surface_spec",
            "provenance": "_source",
        }
        for family, key in families.items():
            self.assertIn(key, data, f"Family {family!r} representative key {key!r} missing")

    async def test_F06_mode_param_accepted(self):
        """mode query parameter must be accepted without error."""
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified?mode=deep_thinking")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("active_surface_spec", data)

    async def test_F08_generated_at_is_recent_timestamp(self):
        before = time.time() - 5
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        after = time.time() + 5
        data = resp.json()
        ts = data.get("generated_at", 0)
        self.assertGreater(ts, before)
        self.assertLess(ts, after)

    async def test_F09_android_section_in_response(self):
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        data = resp.json()
        self.assertIn("android_ecosystem", data)
        self.assertIn("android_device_execution_digest", data)

    async def test_F10_readiness_verdict_in_response(self):
        async with await self._client() as client:
            resp = await client.get("/api/v1/panel/unified")
        data = resp.json()
        self.assertIn("readiness_verdict", data)
        self.assertIn(data["readiness_verdict"], {"READY", "BLOCKED", "DEGRADED", "UNKNOWN"})


# ---------------------------------------------------------------------------
# G. Singleton management
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    unittest.main()
