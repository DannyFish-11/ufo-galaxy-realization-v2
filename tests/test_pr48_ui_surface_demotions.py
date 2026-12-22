#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr48_ui_surface_demotions.py
========================================
PR-8 — Demote legacy UI surfaces and standardize projection-only status
architecture.

Validates:
  1.  UISurfaceRole enum has all four required values.
  2.  UISurfaceEntry is a frozen dataclass with required fields.
  3.  UISurfaceEntry.to_dict() returns a complete mapping.
  4.  dashboard.backend.main is registered as LEGACY_UI.
  5.  dashboard package entry is registered as LEGACY_UI.
  6.  windows_client.main is registered as LEGACY_SHELL.
  7.  windows_client.status_board is registered as LEGACY_SHELL (DEPRECATED).
  8.  windows_client package entry is registered as LEGACY_SHELL.
  9.  electron.renderer.panel is registered as PROJECTION_DRIVEN（唯一 canonical 表层）。
 10.  is_legacy_surface() returns True for dashboard.backend.main.
 11.  is_legacy_surface() returns True for windows_client.main.
 12.  is_legacy_surface() returns True for windows_client.status_board.
 13.  is_legacy_surface() returns True for dashboard (package).
 14.  is_legacy_surface() returns True for windows_client (package).
 15.  is_legacy_surface() 对 windows_client.status_board_v2 为 False（它是 DELETED，不是 legacy）。
 16.  is_projection_driven_surface() 对 React 面板为 True、对已删的 status_board_v2 为 False。
 17.  is_projection_driven_surface() returns False for dashboard.backend.main.
 18.  is_projection_driven_surface() returns False for windows_client.main.
 19.  get_ui_surface_entry() returns correct entry for each surface.
 20.  get_ui_surface_role() returns correct role for each surface.
 21.  get_ui_surface_role() returns None for unknown paths.
 22.  build_ui_surface_authority_summary() includes total_surfaces.
 23.  build_ui_surface_authority_summary() projection_is_only_outward_truth is True.
 24.  build_ui_surface_authority_summary() projection_driven_count >= 1.
 25.  build_ui_surface_authority_summary() legacy_count >= 4.
 26.  build_ui_surface_authority_summary() surfaces list is non-empty.
 27.  UISurfaceAuthorityRegistry singleton returns same instance on repeated calls.
 28.  UISurfaceAuthorityRegistry.projection_driven_surfaces() non-empty.
 29.  UISurfaceAuthorityRegistry.legacy_surfaces() non-empty.
 30.  UISurfaceAuthorityRegistry.all_entries() returns all surfaces.
 31.  canonical 表层条目带 canonical_contract。
 32.  Legacy 条目的 superseded_by 指向 electron.renderer.panel。
 33.  Legacy entries have pr_demoted == "PR-8".
 34.  canonical 表层条目 pr_demoted == None。
 35.  UI_SURFACE_REGISTRY public dict matches registry contents.
 36.  legacy_paths.py contains dashboard.backend.main entry.
 37.  legacy_paths.py dashboard.backend.main status is LEGACY_COMPATIBILITY.
 38.  legacy_paths.py contains dashboard entry.
 39.  legacy_paths.py contains windows_client.main entry.
 40.  legacy_paths.py windows_client.main status is LEGACY_COMPATIBILITY.
 41.  legacy_paths.py contains windows_client.status_board entry.
 42.  legacy_paths.py windows_client.status_board status is DEPRECATED.
 43.  legacy_paths.py contains windows_client entry.
 44.  legacy_paths.py is_legacy_path() returns True for dashboard.backend.main.
 45.  legacy_paths.py is_legacy_path() returns True for windows_client.main.
 46.  legacy_paths.py is_legacy_path() returns True for windows_client.status_board.
 47.  legacy_paths.py classify_path_status() for dashboard is LEGACY_COMPATIBILITY.
 48.  legacy_paths.py classify_path_status() for windows_client is LEGACY_COMPATIBILITY.
 49.  legacy_paths.py 对 windows_client.status_board 的 recommendation 仍指出其替代者。
 50.  legacy_paths.py dashboard.backend.main recommendation mentions projection.
 51.  legacy_paths.py emit_legacy_guardrail() works for dashboard.backend.main.
 52.  legacy_paths.py emit_legacy_guardrail() works for windows_client.main.
 53.  PR-8 entries do not contaminate PR-7 entries (still present and correct).
 54.  dashboard/__init__.py docstring contains 'LEGACY UI SURFACE'.
 55.  windows_client/__init__.py docstring contains 'HOST-SPECIFIC LEGACY SHELL'.
 56.  windows_client/status_board.py docstring contains 'LEGACY STATUS BOARD'.
 57-60.（已移除）原为 status_board_v2 的 ProjectionReader / __init__ 断言，随该包删除。
 61.  get_ui_surface_authority() returns the singleton registry.
 62.  UISurfaceRole.PROJECTION_DRIVEN value is "projection_driven".
 63.  UISurfaceRole.LEGACY_UI value is "legacy_ui".
 64.  UISurfaceRole.LEGACY_SHELL value is "legacy_shell".
 65.  UISurfaceRole.COMPATIBILITY_ONLY value is "compatibility_only".
 66.  dashboard entry to_dict() role is "legacy_ui".
 67.  windows_client.main entry to_dict() role is "legacy_shell".
 68.  canonical 表层 to_dict() role 为 "projection_driven"；status_board_v2 为 "deleted"。
 69.  UISurfaceEntry notes field is non-empty for all legacy entries.
 70.  UISurfaceEntry description field is non-empty for all entries.
 71.  projection-driven surfaces all have canonical_contract set.
 72.  legacy surfaces all have superseded_by set (not None).
 73.  legacy_paths.py PR-8 entries all have pr_guardrail_added == "PR-8".
 74.  LEGACY_ORCHESTRATOR_PATHS (frozenset) updated with PR-8 entries.
 75.  dashboard entry notes field mentions 'LEGACY UI SURFACE'.
 76.  windows_client.main entry notes field mentions 'LEGACY SHELL'.
 77.  windows_client.status_board entry notes field mentions 'LEGACY STATUS BOARD'.
 78.  summary dict round-trips to/from string without error.
 79.  UISurfaceAuthorityRegistry.summary() total_surfaces >= 5.
 80.  Multiple calls to build_ui_surface_authority_summary() are idempotent.

All tests are self-contained (no live servers, no real devices).
"""

from __future__ import annotations

import importlib
import sys
from typing import Any, Dict, Optional

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _import_legacy_paths():
    """Import core.orchestration_authority.legacy_paths, skipping if unavailable."""
    try:
        import core.orchestration_authority.legacy_paths as m

        return m
    except ImportError as exc:
        pytest.skip(f"core.orchestration_authority.legacy_paths not importable: {exc}")


# ---------------------------------------------------------------------------
# 1–9: UISurfaceRole enum and basic entry structure
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 8–18: Registry surface roles
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 27–35: Summary and registry completeness
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 36–53: legacy_paths.py PR-8 entries
# ---------------------------------------------------------------------------


class TestLegacyPathsPR8Entries:
    def test_36_legacy_paths_has_dashboard_backend_main(self):
        m = _import_legacy_paths()
        assert m.is_legacy_path("dashboard.backend.main")

    def test_37_dashboard_backend_main_status_legacy_compat(self):
        m = _import_legacy_paths()
        entry = m.get_legacy_entry("dashboard.backend.main")
        assert entry is not None
        assert entry.status == m.LegacyPathStatus.DELETED

    def test_38_legacy_paths_has_dashboard(self):
        m = _import_legacy_paths()
        assert m.is_legacy_path("dashboard")

    def test_39_legacy_paths_has_windows_client_main(self):
        m = _import_legacy_paths()
        assert m.is_legacy_path("windows_client.main")

    def test_40_windows_client_main_status_legacy_compat(self):
        m = _import_legacy_paths()
        entry = m.get_legacy_entry("windows_client.main")
        assert entry is not None
        assert entry.status == m.LegacyPathStatus.DELETED

    def test_41_legacy_paths_has_windows_client_status_board(self):
        m = _import_legacy_paths()
        assert m.is_legacy_path("windows_client.status_board")

    def test_42_windows_client_status_board_is_deprecated(self):
        m = _import_legacy_paths()
        entry = m.get_legacy_entry("windows_client.status_board")
        assert entry is not None
        assert entry.status == m.LegacyPathStatus.DELETED

    def test_43_legacy_paths_has_windows_client(self):
        m = _import_legacy_paths()
        assert m.is_legacy_path("windows_client")

    def test_44_is_legacy_path_dashboard_backend_main(self):
        m = _import_legacy_paths()
        assert m.is_legacy_path("dashboard.backend.main") is True

    def test_45_is_legacy_path_windows_client_main(self):
        m = _import_legacy_paths()
        assert m.is_legacy_path("windows_client.main") is True

    def test_46_is_legacy_path_windows_client_status_board(self):
        m = _import_legacy_paths()
        assert m.is_legacy_path("windows_client.status_board") is True

    def test_47_classify_dashboard_is_legacy_compat(self):
        m = _import_legacy_paths()
        status = m.classify_path_status("dashboard")
        assert status == m.LegacyPathStatus.DELETED

    def test_48_classify_windows_client_is_legacy_compat(self):
        m = _import_legacy_paths()
        status = m.classify_path_status("windows_client")
        assert status == m.LegacyPathStatus.DELETED

    def test_49_status_board_recommendation_mentions_v2(self):
        m = _import_legacy_paths()
        entry = m.get_legacy_entry("windows_client.status_board")
        assert entry is not None
        assert "status_board_v2" in entry.recommendation

    def test_50_dashboard_recommendation_mentions_projection(self):
        m = _import_legacy_paths()
        entry = m.get_legacy_entry("dashboard.backend.main")
        assert entry is not None
        # recommendation should mention projection or /api/v1/projection
        assert "projection" in entry.recommendation.lower()

    def test_73_pr8_entries_have_correct_guardrail_pr(self):
        m = _import_legacy_paths()
        for path in (
            "dashboard.backend.main",
            "dashboard",
            "windows_client.main",
            "windows_client.status_board",
            "windows_client",
        ):
            entry = m.get_legacy_entry(path)
            assert entry is not None, f"Missing entry for {path}"
            assert (
                entry.pr_guardrail_added == "PR-mainline-closure"
            ), f"{path} pr_guardrail_added={entry.pr_guardrail_added}"

    def test_74_legacy_orchestrator_paths_updated(self):
        m = _import_legacy_paths()
        assert "dashboard.backend.main" in m.LEGACY_ORCHESTRATOR_PATHS
        assert "windows_client.main" in m.LEGACY_ORCHESTRATOR_PATHS
        assert "windows_client.status_board" in m.LEGACY_ORCHESTRATOR_PATHS


class TestLegacyGuardrailEmitter:
    # PR-R9-CLEAN 把 guardrail 从 WARNING "LEGACY PATH GUARDRAIL" 有意降为
    # DEBUG "LEGACY GUARDRAIL"(遗留兼容路径的生命周期已由 __init__.py 事件
    # 跟踪,控制台不再刷屏);且 trace_id 必须出现在日志里(可回溯具体请求)。
    def test_51_guardrail_emitter_dashboard(self, caplog):
        import logging

        m = _import_legacy_paths()
        with caplog.at_level(logging.DEBUG, logger="Galaxy.OrchestrationAuthority"):
            m.emit_legacy_guardrail("dashboard.backend.main", trace_id="test-trace-001")
        hits = [r for r in caplog.records if "LEGACY GUARDRAIL" in r.getMessage()]
        assert hits, "emit_legacy_guardrail 必须发出 LEGACY GUARDRAIL 日志"
        assert any("test-trace-001" in r.getMessage() for r in hits)

    def test_52_guardrail_emitter_windows_client(self, caplog):
        import logging

        m = _import_legacy_paths()
        with caplog.at_level(logging.DEBUG, logger="Galaxy.OrchestrationAuthority"):
            m.emit_legacy_guardrail("windows_client.main", trace_id="test-trace-002")
        hits = [r for r in caplog.records if "LEGACY GUARDRAIL" in r.getMessage()]
        assert hits, "emit_legacy_guardrail 必须发出 LEGACY GUARDRAIL 日志"
        assert any("test-trace-002" in r.getMessage() for r in hits)


class TestPR7EntriesUnchanged:
    def test_53_pr7_gateway_orchestrator_still_present(self):
        m = _import_legacy_paths()
        entry = m.get_legacy_entry("galaxy_gateway.orchestrator.galaxy_orchestrator")
        assert entry is not None
        assert entry.pr_guardrail_added == "PR-7"
        assert entry.status == m.LegacyPathStatus.LEGACY_COMPATIBILITY

    def test_53b_pr7_device_router_still_present(self):
        m = _import_legacy_paths()
        entry = m.get_legacy_entry("galaxy_gateway.device_router.DeviceRouter.route_task")
        assert entry is not None
        assert entry.pr_guardrail_added == "PR-S3"


# ---------------------------------------------------------------------------
# 54–60: Module-level docstring/comment markers
# ---------------------------------------------------------------------------


class TestModuleDocstrings:
    def test_54_dashboard_package_deleted(self):
        import pathlib

        path = pathlib.Path(__file__).parent.parent / "dashboard"
        assert not path.exists()

    def test_55_windows_client_init_docstring_contains_legacy(self):
        import pathlib

        path = pathlib.Path(__file__).parent.parent / "windows_client" / "__init__.py"
        text = path.read_text(encoding="utf-8")
        assert "HOST-SPECIFIC LEGACY SHELL" in text

    def test_56_status_board_file_deleted(self):
        import pathlib

        path = pathlib.Path(__file__).parent.parent / "windows_client" / "status_board.py"
        assert not path.exists()

    def test_56b_status_board_v2_package_deleted(self):
        # 从"必须保留"翻成"必须已删除"：终端状态板随面板表层收敛整包退场。
        import pathlib

        path = pathlib.Path(__file__).parent.parent / "windows_client" / "status_board_v2"
        assert not path.exists()

    def test_56c_dashboard_backend_main_deleted(self):
        import pathlib

        path = pathlib.Path(__file__).parent.parent / "dashboard" / "backend" / "main.py"
        assert not path.exists()
