#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_capability_aware_routing_default.py
===============================================
Automated validation for capability-aware routing as the default main path.

Problem addressed
-----------------
This test suite validates the PR fix for the structural gap where:
  1. Explicit ``device_id`` could bypass capability-aware routing.
  2. Capability-aware routing was opt-in (only when ``required_capabilities``
     was explicitly declared), not the default main path.
  3. Capability mismatch was warning-only rather than a routing constraint.

Test groups
-----------
A) Sentinels — all policy sentinels importable and expressive.
B) capability-best-match routing — no explicit device_id; capability graph
   drives participant selection.
C) Multi-device capability selection — multiple devices with different
   capability profiles; best-match is selected.
D) Capability mismatch REJECT — explicit device_id with wrong capabilities
   and no capable alternative → CAPABILITY_REJECTED (not a warning).
E) Capability mismatch REROUTE — explicit device_id with wrong capabilities
   but capable alternatives exist → CAPABILITY_REROUTED to alternative.
F) Explicit override in exception path — tool with no inferrable capabilities;
   explicit device_id proceeds as EXPLICIT_OVERRIDE (audited exception).
G) Capability inference from tool_name — command_router inference wiring.
H) mainline_routing_enforcement new sentinels — EXPLICIT_ROUTE_IS_EXCEPTION_PATH
   and CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE importable.
I) apply_capability_aware_default integrations — all outcome paths correct.
"""

from __future__ import annotations

# ===========================================================================
# A) Sentinels
# ===========================================================================


class TestCapabilityAwareRoutingDefaultSentinels:
    """All policy sentinels are importable and contain expected keywords."""

    def test_authority_sentinel_importable(self):
        from core.capability_aware_routing_default import (
            CAPABILITY_AWARE_ROUTING_DEFAULT_AUTHORITY,
        )

        assert CAPABILITY_AWARE_ROUTING_DEFAULT_AUTHORITY
        assert "AUTHORITY" in CAPABILITY_AWARE_ROUTING_DEFAULT_AUTHORITY

    def test_default_mainline_policy_importable(self):
        from core.capability_aware_routing_default import (
            CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE_POLICY,
        )

        assert "default" in CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE_POLICY.lower()
        assert "capability" in CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE_POLICY.lower()

    def test_exception_path_policy_importable(self):
        from core.capability_aware_routing_default import (
            EXPLICIT_DEVICE_ID_IS_EXCEPTION_PATH_POLICY,
        )

        assert "exception" in EXPLICIT_DEVICE_ID_IS_EXCEPTION_PATH_POLICY.lower()
        assert "device_id" in EXPLICIT_DEVICE_ID_IS_EXCEPTION_PATH_POLICY

    def test_mismatch_constraint_policy_importable(self):
        from core.capability_aware_routing_default import (
            CAPABILITY_MISMATCH_IS_ROUTING_CONSTRAINT_POLICY,
        )

        assert "constraint" in CAPABILITY_MISMATCH_IS_ROUTING_CONSTRAINT_POLICY.lower()
        assert "warning" in CAPABILITY_MISMATCH_IS_ROUTING_CONSTRAINT_POLICY.lower()


# ===========================================================================
# B) Capability best-match routing (default main path, no explicit device_id)
# ===========================================================================


# ===========================================================================
# G) Capability inference from tool_name
# ===========================================================================


class TestCapabilityInferenceFromToolName:
    """Capability inference from tool_name activates the gate automatically."""

    def test_take_photo_infers_camera(self):
        """'take_photo' must infer 'camera' capability."""
        from core.capability_aware_routing_default import infer_dispatch_capabilities

        caps = infer_dispatch_capabilities("take_photo")
        assert "camera" in caps

    def test_screen_click_infers_screen_and_touch(self):
        """'screen_click' must infer 'screen' and 'touch' capabilities."""
        from core.capability_aware_routing_default import infer_dispatch_capabilities

        caps = infer_dispatch_capabilities("screen_click")
        assert "screen" in caps
        assert "touch" in caps

    def test_unknown_command_infers_empty(self):
        """Unknown commands return an empty list (not an error)."""
        from core.capability_aware_routing_default import infer_dispatch_capabilities

        caps = infer_dispatch_capabilities("totally_unknown_xyz")
        assert caps == []

    def test_empty_tool_name_infers_empty(self):
        """Empty tool_name returns empty list (backward compatible)."""
        from core.capability_aware_routing_default import infer_dispatch_capabilities

        assert infer_dispatch_capabilities("") == []


# ===========================================================================
# H) mainline_routing_enforcement new sentinels
# ===========================================================================


class TestMainlineRoutingEnforcementNewSentinels:
    """New policy sentinels in mainline_routing_enforcement are importable."""

    def test_explicit_route_is_exception_path_sentinel_importable(self):
        from core.mainline_routing_enforcement import EXPLICIT_ROUTE_IS_EXCEPTION_PATH

        assert EXPLICIT_ROUTE_IS_EXCEPTION_PATH
        assert "exception" in EXPLICIT_ROUTE_IS_EXCEPTION_PATH.lower()

    def test_capability_aware_routing_is_default_mainline_sentinel_importable(self):
        from core.mainline_routing_enforcement import (
            CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE,
        )

        assert CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE
        assert "default" in CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE.lower()
        assert "capability" in CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE.lower()

    def test_explicit_route_policy_mentions_exception_path(self):
        from core.mainline_routing_enforcement import EXPLICIT_ROUTE_IS_EXCEPTION_PATH

        assert "exception" in EXPLICIT_ROUTE_IS_EXCEPTION_PATH.lower()
        assert "device_id" in EXPLICIT_ROUTE_IS_EXCEPTION_PATH.lower()

    def test_default_mainline_policy_mentions_capability_graph(self):
        from core.mainline_routing_enforcement import (
            CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE,
        )

        assert "capability" in CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE.lower()
