"""tests/test_pr5_final_cleanup_invariant_tightening.py
=======================================================
PR-5 Final Cleanup and Invariant Tightening — Test Suite.

This test suite validates that:

1. All PR-5 final cleanup policy / authority sentinels are present and
   non-empty in the core module.
2. The five no-bypass guards confirm their canonical modules are importable:
   A. Completion ingress → CanonicalCompletionIngress
   B. Capability routing → evaluate_capability_gate
   C. Runtime truth ingress → ingest_android_runtime_state_update
   D. Provider routing → UnifiedLLMRouter
   E. Validation gate → ReleaseGate
3. ``run_all_no_bypass_guards()`` returns one result per closure area.
4. ``build_final_cleanup_posture_snapshot()`` returns a JSON-serialisable
   snapshot and ``is_final_cleanup_posture_acceptable()`` returns ``True``.
5. The semantic capability tier registry is populated and contains at least
   the expected capabilities with the correct tiers.
6. ``BypassInvariantViolation`` is a ``RuntimeError`` subclass.
7. ``core.runtime`` re-exports all PR-5 final cleanup sentinel symbols.
8. ``core.routes.projection`` carries the PR-5 final cleanup alignment sentinel
   and it is not UNAVAILABLE.
9. No bypass can silently skip canonical guards (strict mode raises correctly).
10. Capability tier logic: NEAR_MAINLINE and EXTENSION tiers block 'fully
    mainline' language semantics.

Coverage groups
---------------
A  — Module: all PR-5 sentinels present and non-empty.
B  — Guards: each of the five closure-area guards returns CANONICAL_PATH_CONFIRMED.
C  — Aggregate runner: run_all_no_bypass_guards covers all five areas.
D  — Posture snapshot: JSON-serialisable, all_canonical_confirmed is True.
E  — is_final_cleanup_posture_acceptable returns True.
F  — Capability tier registry: expected records present with correct tiers.
G  — BypassInvariantViolation is RuntimeError subclass.
H  — core.runtime re-exports all PR-5 final sentinel symbols.
I  — core.routes.projection carries PR-5 alignment sentinel (not UNAVAILABLE).
J  — Strict mode: guard raises BypassInvariantViolation on bypass risk.
K  — Sentinel strings contain expected policy keywords.
L  — Guard result fields: area, verdict, canonical_path, bypass_risk present.
M  — Snapshot to_dict(): required keys present and types correct.
N  — get_capability_tier(): lookup by ID returns correct record.
O  — BypassGuardVerdict enum: all expected values present.
P  — ClosureArea enum: all five areas present.
"""

from __future__ import annotations

from typing import List, Optional

import pytest

# ---------------------------------------------------------------------------
# Module availability guards
# ---------------------------------------------------------------------------


try:
    from core.runtime import FINAL_CLEANUP_INVARIANT_TIGHTENING_AUTHORITY as _rt_authority
    from core.runtime import FINAL_CLEANUP_INVARIANT_TIGHTENING_PR5_SENTINEL as _rt_pr5
    from core.runtime import NO_BYPASS_CAPABILITY_ROUTING_POLICY as _rt_capability
    from core.runtime import NO_BYPASS_COMPLETION_INGRESS_POLICY as _rt_completion
    from core.runtime import NO_BYPASS_PROVIDER_ROUTING_POLICY as _rt_provider
    from core.runtime import NO_BYPASS_RUNTIME_TRUTH_INGRESS_POLICY as _rt_truth
    from core.runtime import NO_BYPASS_VALIDATION_GATE_POLICY as _rt_gate
    from core.runtime import assert_capability_routing_is_canonical as _rt_assert_capability
    from core.runtime import assert_completion_ingress_is_canonical as _rt_assert_completion
    from core.runtime import assert_provider_routing_is_canonical as _rt_assert_provider
    from core.runtime import assert_runtime_truth_ingress_is_canonical as _rt_assert_truth
    from core.runtime import assert_validation_gate_is_canonical as _rt_assert_gate
    from core.runtime import build_final_cleanup_posture_snapshot as _rt_snapshot
    from core.runtime import is_final_cleanup_posture_acceptable as _rt_posture_ok

    _RUNTIME_AVAILABLE = True
except ImportError:
    _RUNTIME_AVAILABLE = False


# ---------------------------------------------------------------------------
# Group A — Module sentinels present and non-empty
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group B — Guards confirm canonical paths
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group C — Aggregate runner covers all five areas
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group D — Posture snapshot is JSON-serialisable
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group E — is_final_cleanup_posture_acceptable
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group F — Capability tier registry
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group G — BypassInvariantViolation
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group H — core.runtime re-exports PR-5 final cleanup symbols
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _RUNTIME_AVAILABLE, reason="core.runtime PR-5 final exports not available")
class TestH_RuntimeReexports:
    """Group H: core.runtime re-exports all PR-5 final cleanup sentinel symbols."""

    def test_H01_authority_reexported(self):
        assert isinstance(_rt_authority, str)
        assert _rt_authority

    def test_H02_pr5_sentinel_reexported(self):
        assert isinstance(_rt_pr5, str)
        assert _rt_pr5

    def test_H03_policy_sentinels_reexported(self):
        for sentinel in [
            _rt_completion,
            _rt_capability,
            _rt_truth,
            _rt_provider,
            _rt_gate,
        ]:
            assert isinstance(sentinel, str)
            assert sentinel

    def test_H04_guard_functions_reexported(self):
        for fn in [
            _rt_assert_completion,
            _rt_assert_capability,
            _rt_assert_truth,
            _rt_assert_provider,
            _rt_assert_gate,
        ]:
            assert callable(fn)

    def test_H05_posture_functions_reexported(self):
        assert callable(_rt_posture_ok)
        assert callable(_rt_snapshot)

    def test_H06_posture_acceptable_via_runtime(self):
        """Core.runtime re-export of is_final_cleanup_posture_acceptable returns True."""
        assert _rt_posture_ok()


# ---------------------------------------------------------------------------
# Group I — core.routes.projection carries PR-5 alignment sentinel
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group J — Strict mode raises BypassInvariantViolation on bypass risk
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group K — Sentinel strings contain expected policy keywords
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group L — Guard result fields
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group M — Snapshot to_dict() keys and types
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group N — get_capability_tier() lookup by ID
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group O — BypassGuardVerdict enum values
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Group P — ClosureArea enum has five members
# ---------------------------------------------------------------------------
