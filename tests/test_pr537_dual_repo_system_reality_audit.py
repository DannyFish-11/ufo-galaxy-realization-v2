#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr537_dual_repo_system_reality_audit.py
===================================================
PR-537: Dual-Repo System Reality Audit — validation test suite.

Problem addressed
-----------------
Prior PRs introduced rich readiness / governance / acceptance machinery.
None of them answered, in a single automated verification pass, the
engineering-honest question:

    *Based solely on real importable code, real test files, and real CI
    workflows, which dual-repo capabilities are implemented / mainchained /
    automated-verified — and which are only nominally present?*

This test suite validates the ``core.dual_repo_system_reality_audit`` module
that closes that gap.

Coverage matrix
---------------
Group A — Module-level: sentinels, enums, __all__
  A01. Module importable; authority and PR537 sentinels present and non-empty.
  A02. All five policy sentinels are non-empty strings.
  A03. MaturityLabel has exactly five values.
  A04. MaturityLabel ordinal order: nominally=0, partially=1, implemented=2,
       mainchained=3, automated_verified=4.
  A05. MaturityLabel.is_blocking True for nominally_present_not_closed.
  A06. MaturityLabel.is_blocking True for partially_implemented.
  A07. MaturityLabel.is_blocking False for implemented.
  A08. MaturityLabel.is_blocking False for mainchained.
  A09. MaturityLabel.is_blocking False for automated_verified.
  A10. MaturityLabel.from_string with valid value.
  A11. MaturityLabel.from_string with invalid value → nominally_present_not_closed.
  A12. MaturityLabel.from_string with non-string → nominally_present_not_closed.
  A13. AuditDimension has exactly five values.
  A14. AuditDimension.all_dimensions() returns list of length 5.
  A15. AuditDimension.from_string with valid value.
  A16. AuditDimension.from_string with invalid/non-string →
       main_chain_authenticity.
  A17. SystemRealityVerdict has exactly four values.
  A18. SystemRealityVerdict.is_baseline_established True only for
       platform_baseline_established.
  A19. SystemRealityVerdict.has_critical_gaps True only for
       critical_gaps_blocking_baseline.
  A20. SystemRealityVerdict.is_inconclusive True only for
       insufficient_evidence_to_conclude.
  A21. SystemRealityVerdict.from_string with valid value.
  A22. SystemRealityVerdict.from_string with invalid → insufficient_evidence.
  A23. __all__ contains all required public names.

Group B — DimensionAuditEntry
  B01. Default construction works; required fields present.
  B02. to_dict() returns all required keys.
  B03. to_json() produces valid JSON.
  B04. from_dict(to_dict()) round-trip preserves all fields.
  B05. from_dict with empty/missing keys returns safe defaults.

Group C — DualRepoRealityAuditReport
  C01. Default construction works; required fields present.
  C02. to_dict() returns all required top-level keys.
  C03. to_json() produces valid JSON.
  C04. from_dict(to_dict()) round-trip preserves all fields.
  C05. get_dimension_entry() returns correct entry.
  C06. get_dimension_entry() returns None for missing dimension.
  C07. dimensions list is embedded correctly in to_dict().

Group D — build_dual_repo_reality_audit() — live probe
  D01. Returns a DualRepoRealityAuditReport.
  D02. Report has a non-empty report_id.
  D03. Report generated_at is a positive float.
  D04. Report has exactly 5 dimension entries.
  D05. All 5 AuditDimension values are represented in the report.
  D06. Each dimension entry has a non-empty evidence_summary.
  D07. Each dimension entry has a non-empty verdict_rationale.
  D08. system_verdict is a valid SystemRealityVerdict value.
  D09. main_chain_authenticity_conclusion is a non-empty string.
  D10. recovery_maturity_conclusion is a non-empty string.
  D11. governance_enforcement_conclusion is a non-empty string.
  D12. operational_readiness_contribution is a non-empty string.
  D13. summary is a non-empty string containing 'SYSTEM VERDICT'.
  D14. summary contains 'CONCLUSION' section.
  D15. to_json() of report is valid JSON.
  D16. All dimension maturity values are valid MaturityLabel members.

Group E — Evidence aggregation correctness
  E01. Each dimension entry's code_references contains only importable module
       paths (i.e. every reference in the list was actually importable during
       the audit).
  E02. Each dimension entry's test_references exist as files or are CI job
       references (non-empty strings).
  E03. Blocking gaps list is consistent with dimension gap lists (union).
  E04. Dimension with any gap must have that gap in unresolved_blocking_gaps.
  E05. A dimension with maturity nominally_present_not_closed MUST have at
       least one gap entry.
  E06. A dimension with maturity partially_implemented MUST have at least
       one gap entry.

Group F — Missing evidence / partial evidence behaviour
  F01. DimensionAuditEntry with empty code_references and no test_references
       → maturity defaults to nominally_present_not_closed.
  F02. _compute_verdict: all entries at nominally_present_not_closed →
       critical_gaps_blocking_baseline.
  F03. _compute_verdict: mix of partially_implemented and implemented →
       partial_baseline_significant_gaps.
  F04. _compute_verdict: all entries at implemented or above →
       platform_baseline_established.
  F05. _compute_verdict: fewer than 3 entries → insufficient_evidence.
  F06. Singleton: get_dual_repo_reality_audit() returns same report_id on
       second call (singleton not rebuilt).
  F07. reset_dual_repo_reality_audit() clears singleton; next call returns
       new report_id.

Group G — Fail when critical dimensions cannot be substantiated
  G01. A report where any dimension has maturity nominally_present_not_closed
       MUST have system_verdict == critical_gaps_blocking_baseline.
  G02. A report where any dimension has maturity partially_implemented and
       none is nominally_present MUST have system_verdict ==
       partial_baseline_significant_gaps.
  G03. A report where all dimensions are at or above implemented MUST have
       system_verdict == platform_baseline_established.
  G04. Fail-conservative: a DimensionAuditEntry with no code_references
       MUST NOT have maturity above partially_implemented when the dimension
       auditor is called on an empty environment (simulated by manually
       constructing an entry).
  G05. summary MUST contain the verdict string when system is NOT
       platform_baseline_established.
  G06. unresolved_blocking_gaps is non-empty when any dimension has gaps.
  G07. governance_enforcement_conclusion mentions 'non-enforcing' when the
       distributed_release_gate_skeleton reports is_enforcing=False.

Group H — Policy sentinel assertions
  H01. CODE_GROUNDED_EVIDENCE_ONLY_POLICY contains 'documentation' and
       'excluded'.
  H02. FAIL_CONSERVATIVE_ON_MISSING_MODULE_POLICY contains
       'nominally_present_not_closed'.
  H03. SILENCE_IS_NOT_ACCEPTANCE_POLICY contains 'absence'.
  H04. HONEST_GAP_REPORTING_POLICY contains 'unresolved_blocking_gaps'.
  H05. ADDITIVE_ONLY_NO_MUTATION_POLICY contains 'read-only'.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from typing import Any, Dict, List

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# ---------------------------------------------------------------------------
# Module import
# ---------------------------------------------------------------------------


# ===========================================================================
# Group A — Module-level: sentinels, enums, __all__
# ===========================================================================


# ===========================================================================
# Group B — DimensionAuditEntry
# ===========================================================================


# ===========================================================================
# Group C — DualRepoRealityAuditReport
# ===========================================================================


# ===========================================================================
# Group D — build_dual_repo_reality_audit() — live probe
# ===========================================================================


class TestLiveAudit:
    """Live audit tests — share a single report across all tests in the
    group to avoid redundant probing."""

    def test_D02_non_empty_report_id(self, report):
        assert isinstance(report.report_id, str)
        assert len(report.report_id) > 0

    def test_D03_generated_at_positive(self, report):
        assert report.generated_at > 0

    def test_D04_exactly_five_dimension_entries(self, report):
        assert len(report.dimensions) == 5

    def test_D06_each_entry_has_non_empty_evidence_summary(self, report):
        for entry in report.dimensions:
            assert entry.evidence_summary, f"Empty evidence_summary for {entry.dimension.value}"

    def test_D07_each_entry_has_non_empty_verdict_rationale(self, report):
        for entry in report.dimensions:
            assert entry.verdict_rationale, f"Empty verdict_rationale for {entry.dimension.value}"

    def test_D09_main_chain_conclusion_non_empty(self, report):
        assert report.main_chain_authenticity_conclusion
        assert isinstance(report.main_chain_authenticity_conclusion, str)

    def test_D10_recovery_conclusion_non_empty(self, report):
        assert report.recovery_maturity_conclusion
        assert isinstance(report.recovery_maturity_conclusion, str)

    def test_D11_governance_conclusion_non_empty(self, report):
        assert report.governance_enforcement_conclusion
        assert isinstance(report.governance_enforcement_conclusion, str)

    def test_D12_readiness_conclusion_non_empty(self, report):
        assert report.operational_readiness_contribution
        assert isinstance(report.operational_readiness_contribution, str)

    def test_D13_summary_contains_system_verdict_header(self, report):
        assert "SYSTEM VERDICT" in report.summary

    def test_D14_summary_contains_conclusion_section(self, report):
        assert "CONCLUSION" in report.summary

    def test_D15_to_json_produces_valid_json(self, report):
        j = report.to_json()
        parsed = json.loads(j)
        assert isinstance(parsed, dict)
        assert "system_verdict" in parsed


# ===========================================================================
# Group E — Evidence aggregation correctness
# ===========================================================================


class TestEvidenceAggregation:

    def test_E01_code_references_are_importable_modules(self, report):
        """Every module in code_references must actually be importable."""
        import importlib

        for entry in report.dimensions:
            for ref in entry.code_references:
                # Only try to import dotted Python module paths (not file paths)
                if not ref.startswith(".") and not ref.startswith("/") and os.sep not in ref:
                    try:
                        importlib.import_module(ref)
                    except Exception as exc:
                        pytest.fail(
                            f"code_reference '{ref}' in dimension "
                            f"'{entry.dimension.value}' is not importable: {exc}"
                        )

    def test_E02_test_references_are_non_empty_strings(self, report):
        for entry in report.dimensions:
            for ref in entry.test_references:
                assert isinstance(ref, str) and len(ref) > 0, f"Empty test_reference in {entry.dimension.value}"

    def test_E03_blocking_gaps_consistent_with_dimension_gaps(self, report):
        """Every gap in every dimension entry must appear in
        unresolved_blocking_gaps (possibly as a substring)."""
        for entry in report.dimensions:
            for gap in entry.gaps:
                # The gap should appear (dimension-prefixed) in the report
                found = any(gap in bg or entry.dimension.value in bg for bg in report.unresolved_blocking_gaps)
                assert found, (
                    f"Gap not represented in unresolved_blocking_gaps:\n"
                    f"  dimension={entry.dimension.value}\n"
                    f"  gap={gap!r}"
                )

    def test_E04_dimension_with_gaps_contributes_to_blocking_gaps(self, report):
        dims_with_gaps = {e.dimension for e in report.dimensions if e.gaps}
        if dims_with_gaps:
            assert (
                len(report.unresolved_blocking_gaps) > 0
            ), "Dimensions have gaps but unresolved_blocking_gaps is empty."


# ===========================================================================
# Group F — Missing evidence / partial evidence behaviour
# ===========================================================================


# ===========================================================================
# Group G — Fail when critical dimensions cannot be substantiated
# ===========================================================================


# ===========================================================================
# Group H — Policy sentinel assertions
# ===========================================================================
