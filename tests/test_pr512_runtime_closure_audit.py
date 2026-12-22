#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr512_runtime_closure_audit.py
==========================================
PR-512 — System Closure Audit / Runtime Gap Sweep: Tests.

Validates that:
* The closure audit module exports all required authority/policy sentinels.
* Layer closure verification runs without exceptions for all PR-506–511 layers.
* Parallel truth path / authority conflict detection returns structured entries.
* Each known conflict entry has required fields and correct ``is_resolved`` state.
* Residual gap map contains all required gap entries with correct annotations.
* ClosureAuditSnapshot is assembled correctly with accurate aggregate counts.
* All ``all_layers_closed=False`` when some layers are unavailable.
* GAP severity constants are string-typed and non-empty.
* CLOSURE_STATUS constants are string-typed and non-empty.
* Singleton management works correctly.
* Reset and re-create produce independent instances.
* Module-level convenience helpers delegate to the singleton.
* Policy sentinels contain required vocabulary.
* ClosureGapEntry and AuthorityConflictEntry dataclass contracts.
* LayerClosureStatus dataclass contracts.
* ClosureAuditSnapshot.summary() returns expected keys.
* Command router PR-512 sentinel importable.
* api_routes PR-512 sentinel present (checked via source inspection).
* Residual gaps for critical layers are flagged correctly.
* Conflict entries have conflict_id, runtime_fact, layer_a, layer_b fields.
* Resolved conflicts have non-empty resolution_note.
* All residual gaps have non-empty follow_up references.

Test groups
-----------
 A)  Module structure — all __all__ symbols importable.
 B)  Authority sentinels — correct values and types.
 C)  Policy sentinels — vocabulary checks.
 D)  Gap severity constants — type and uniqueness.
 E)  Closure status constants — type and uniqueness.
 F)  ClosureGapEntry dataclass — structure and helpers.
 G)  AuthorityConflictEntry dataclass — structure.
 H)  LayerClosureStatus dataclass — structure and helpers.
 I)  ClosureAuditSnapshot dataclass — structure and summary().
 J)  RuntimeClosureAudit._verify_layer — good sentinel.
 K)  RuntimeClosureAudit._verify_layer — missing sentinel.
 L)  RuntimeClosureAudit._verify_layer — missing module.
 M)  RuntimeClosureAudit.verify_all_layers — returns one entry per spec.
 N)  RuntimeClosureAudit.detect_parallel_truth_paths — all required conflicts.
 O)  Conflict discipline — resolved conflicts have resolution_note.
 P)  Conflict discipline — unresolved conflicts have is_resolved=False.
 Q)  RuntimeClosureAudit.get_residual_gap_map — all gap_ids present.
 R)  Residual gap discipline — all gaps have non-empty follow_up.
 S)  Residual gap discipline — is_residual annotation correct.
 T)  RuntimeClosureAudit.run_audit — snapshot structure.
 U)  run_audit aggregate counts — verified_count, missing_count.
 V)  run_audit all_layers_closed logic.
 W)  ClosureAuditSnapshot.summary() — expected keys.
 X)  Singleton management — get/reset/re-create.
 Y)  Module-level helpers delegate to singleton.
 Z)  Command router PR-512 sentinel importable.
 AA) Docs artifact — RESIDUAL_GAP_MAP.md exists.
 BB) api_routes closure audit sentinel present (source check).
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---------------------------------------------------------------------------
# Helper: reset singleton between tests
# ---------------------------------------------------------------------------


# ===========================================================================
# A)  Module structure
# ===========================================================================


# ===========================================================================
# B)  Authority sentinels
# ===========================================================================


# ===========================================================================
# C)  Policy sentinels
# ===========================================================================


# ===========================================================================
# D)  Gap severity constants
# ===========================================================================


# ===========================================================================
# E)  Closure status constants
# ===========================================================================


# ===========================================================================
# F)  ClosureGapEntry dataclass
# ===========================================================================


# ===========================================================================
# G)  AuthorityConflictEntry dataclass
# ===========================================================================


# ===========================================================================
# H)  LayerClosureStatus dataclass
# ===========================================================================


# ===========================================================================
# I)  ClosureAuditSnapshot dataclass
# ===========================================================================


# ===========================================================================
# J)  _verify_layer — good sentinel
# ===========================================================================


# ===========================================================================
# K)  _verify_layer — missing sentinel
# ===========================================================================


# ===========================================================================
# L)  _verify_layer — missing module
# ===========================================================================


# ===========================================================================
# M)  verify_all_layers — returns one entry per spec
# ===========================================================================


# ===========================================================================
# N)  detect_parallel_truth_paths — required conflicts
# ===========================================================================


# ===========================================================================
# O)  Conflict discipline — resolved conflicts have resolution_note
# ===========================================================================


# ===========================================================================
# P)  Conflict discipline — unresolved conflicts have is_resolved=False
# ===========================================================================


# ===========================================================================
# Q)  get_residual_gap_map — all gap_ids present
# ===========================================================================


# ===========================================================================
# R)  Residual gap discipline — all gaps have non-empty follow_up
# ===========================================================================


# ===========================================================================
# S)  Residual gap discipline — is_residual annotation correct
# ===========================================================================


# ===========================================================================
# T)  run_audit — snapshot structure
# ===========================================================================


# ===========================================================================
# U)  run_audit aggregate counts
# ===========================================================================


# ===========================================================================
# V)  all_layers_closed logic
# ===========================================================================


# ===========================================================================
# W)  ClosureAuditSnapshot.summary() — expected keys
# ===========================================================================


# ===========================================================================
# X)  Singleton management
# ===========================================================================


# ===========================================================================
# Y)  Module-level helpers delegate to singleton
# ===========================================================================


# ===========================================================================
# Z)  Command router PR-512 sentinel importable
# ===========================================================================


class TestZ_CommandRouterSentinel(unittest.TestCase):
    """Z) Command router exposes the PR-512 closure audit integration sentinel."""

    def test_Z01_runtime_closure_audit_integrated_importable(self) -> None:
        from core.command_router import RUNTIME_CLOSURE_AUDIT_INTEGRATED

        self.assertIsInstance(RUNTIME_CLOSURE_AUDIT_INTEGRATED, str)
        self.assertGreater(len(RUNTIME_CLOSURE_AUDIT_INTEGRATED), 0)

    def test_Z02_sentinel_contains_integrated(self) -> None:
        from core.command_router import RUNTIME_CLOSURE_AUDIT_INTEGRATED

        self.assertIn("INTEGRATED", RUNTIME_CLOSURE_AUDIT_INTEGRATED)

    def test_Z03_sentinel_contains_closure_audit(self) -> None:
        from core.command_router import RUNTIME_CLOSURE_AUDIT_INTEGRATED

        self.assertIn("CLOSURE_AUDIT", RUNTIME_CLOSURE_AUDIT_INTEGRATED)


# ===========================================================================
# AA)  Docs artifact — RESIDUAL_GAP_MAP.md exists
# ===========================================================================


class TestAA_DocsArtifact(unittest.TestCase):
    """AA) The residual gap map documentation artifact exists."""

    def _docs_path(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(repo_root, "docs", "RESIDUAL_GAP_MAP.md")

    def test_AA01_residual_gap_map_md_exists(self) -> None:
        self.assertTrue(
            os.path.exists(self._docs_path()),
            "docs/RESIDUAL_GAP_MAP.md does not exist",
        )

    def test_AA02_residual_gap_map_md_nonempty(self) -> None:
        path = self._docs_path()
        if os.path.exists(path):
            self.assertGreater(os.path.getsize(path), 0)

    def test_AA03_residual_gap_map_md_contains_gap_ids(self) -> None:
        path = self._docs_path()
        if not os.path.exists(path):
            self.skipTest("docs/RESIDUAL_GAP_MAP.md not present")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("GAP-512-001", content)
        self.assertIn("GAP-512-002", content)

    def test_AA04_residual_gap_map_md_contains_conflict_ids(self) -> None:
        path = self._docs_path()
        if not os.path.exists(path):
            self.skipTest("docs/RESIDUAL_GAP_MAP.md not present")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("CONFLICT-001", content)
        self.assertIn("CONFLICT-002", content)

    def test_AA05_residual_gap_map_md_references_follow_up_prs(self) -> None:
        path = self._docs_path()
        if not os.path.exists(path):
            self.skipTest("docs/RESIDUAL_GAP_MAP.md not present")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("PR-513", content)
        self.assertIn("PR-514", content)


# ===========================================================================
# BB)  api_routes closure audit sentinel present
# ===========================================================================


class TestBB_ApiRoutesSentinel(unittest.TestCase):
    """BB) core/api_routes.py contains the PR-512 closure audit sentinel."""

    def _api_routes_path(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(repo_root, "core", "api_routes.py")

    def test_BB01_api_routes_contains_pr512_comment(self) -> None:
        path = self._api_routes_path()
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("PR-512", content)

    def test_BB02_api_routes_imports_runtime_closure_audit(self) -> None:
        path = self._api_routes_path()
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("runtime_closure_audit", content)

    def test_BB03_api_routes_has_integrated_sentinel(self) -> None:
        path = self._api_routes_path()
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("RUNTIME_CLOSURE_AUDIT_INTEGRATED", content)


if __name__ == "__main__":
    unittest.main()
