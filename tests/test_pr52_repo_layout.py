#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr52_repo_layout.py
================================

PR-8 (repo-layout) — Repository layout organisation: separate active runtime
assets, desktop-status assets, and legacy/transitional assets.

Validates:
  1.  core/repo_layout_registry.py exists.
  2.  DirectoryRole is importable from core.repo_layout_registry.
  3.  DirectoryRole has ACTIVE_RUNTIME constant.
  4.  DirectoryRole has ACTIVE_DESKTOP_STATUS constant.
  5.  DirectoryRole has ACTIVE_DESKTOP_SHELL constant.
  6.  DirectoryRole has LEGACY_SURFACE constant.
  7.  DirectoryRole has LEGACY_SHELL constant.
  8.  DirectoryRole has TRANSITIONAL constant.
  9.  DirectoryRole has INFRASTRUCTURE constant.
 10.  LayoutZone is importable from core.repo_layout_registry.
 11.  LayoutZone has CORE_RUNTIME constant.
 12.  LayoutZone has DESKTOP_STATUS constant.
 13.  LayoutZone has LEGACY constant.
 14.  LayoutZone has INFRASTRUCTURE constant.
 15.  RepoLayoutEntry is importable and instantiable.
 16.  RepoLayoutEntry.is_active() returns True for ACTIVE_RUNTIME role.
 17.  RepoLayoutEntry.is_active() returns True for ACTIVE_DESKTOP_STATUS role.
 18.  RepoLayoutEntry.is_legacy() returns True for LEGACY_SURFACE role.
 19.  RepoLayoutEntry.is_legacy() returns True for LEGACY_SHELL role.
 20.  RepoLayoutEntry.is_legacy() returns True for TRANSITIONAL role.
 21.  RepoLayoutEntry.to_dict() returns a dict with 'path' key.
 22.  RepoLayoutEntry.to_dict() contains 'role' key.
 23.  RepoLayoutEntry.to_dict() contains 'zone' key.
 24.  RepoLayoutEntry.to_dict() contains 'is_active' key.
 25.  RepoLayoutEntry.to_dict() contains 'is_legacy' key.
 26.  is_active_runtime_directory("core") returns True.
 27.  is_active_runtime_directory("launcher") returns True.
 28.  is_active_runtime_directory("nodes") returns True.
 29.  is_active_runtime_directory("contracts") returns True.
 30.  is_active_runtime_directory("galaxy_gateway") returns True.
 31.  is_active_runtime_directory("desktop_projection") returns True.
 32.  is_active_runtime_directory("electron/renderer/panel") returns True.
 33.  is_active_runtime_directory("windows_client/autonomy") returns True.
 34.  is_legacy_directory("dashboard") returns True.
 35.  is_legacy_directory("windows_client") returns True.
 36.  is_legacy_directory("enhancements") returns True.
 37.  is_active_desktop_status_directory("electron/renderer/panel") returns True.
 38.  is_active_desktop_status_directory("dashboard") returns False.
 39.  get_layout_zone("core") returns LayoutZone.CORE_RUNTIME.
 40.  get_layout_zone("electron/renderer/panel") returns LayoutZone.DESKTOP_STATUS.
 41.  get_layout_zone("dashboard") returns LayoutZone.LEGACY.
 42.  get_layout_zone("docs") returns LayoutZone.INFRASTRUCTURE.
 43.  build_repo_layout_summary() returns a dict.
 44.  build_repo_layout_summary() has 'active_count' key.
 45.  build_repo_layout_summary() has 'legacy_count' key.
 46.  build_repo_layout_summary() active_count >= 5.
 47.  build_repo_layout_summary() legacy_count >= 2.
 48.  build_repo_layout_summary() core_runtime_count >= 5.
 49.  build_repo_layout_summary() desktop_status_count >= 1.
 50.  get_repo_layout_registry() returns singleton RepoLayoutRegistry.
 51.  REPO_LAYOUT_REGISTRY is a dict (public immutable view).
 52.  REPO_LAYOUT_REGISTRY contains 'core' key.
 53.  REPO_LAYOUT_REGISTRY contains 'launcher' key.
 54.  REPO_LAYOUT_REGISTRY contains 'dashboard' key.
 55.  REPO_LAYOUT_REGISTRY contains 'electron/renderer/panel' key.
 56.  REPO_LAYOUT_REGISTRY contains 'enhancements' key.
 57.  docs/REPO_LAYOUT.md exists.
 58.  docs/REPO_LAYOUT.md contains 'active' (case-insensitive).
 59.  docs/REPO_LAYOUT.md contains 'legacy' (case-insensitive).
 60.  docs/REPO_LAYOUT.md references core/.
 61.  docs/REPO_LAYOUT.md references launcher/.
 62.  docs/REPO_LAYOUT.md references nodes/.
 63.  docs/REPO_LAYOUT.md references status_board_v2.
 64.  docs/REPO_LAYOUT.md references DesktopPresenceRuntime.
 65.  windows_client/status_board_v2/ACTIVE_SURFACE.md exists.
 66.  windows_client/status_board_v2/ACTIVE_SURFACE.md contains 'ACTIVE'.
 67.  windows_client/status_board_v2/ACTIVE_SURFACE.md contains 'canonical'.
 68.  windows_client/status_board_v2/ACTIVE_SURFACE.md references projection endpoint.
 69.  enhancements/LEGACY_TRANSITION.md exists.
 70.  enhancements/LEGACY_TRANSITION.md contains 'TRANSITIONAL'.
 71.  enhancements/LEGACY_TRANSITION.md contains 'LEGACY'.
 72.  enhancements/LEGACY_TRANSITION.md references hard-disabled path.
 73.  legacy_paths.py contains PR-8-layout guardrail entries.
 74.  legacy_paths.py registers enhancements.clients.windows_client.run_ui.
 75.  core.repo_layout_registry is JSON-serialisable via build_repo_layout_summary().
"""

from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent


# ── helpers ───────────────────────────────────────────────────────────────────


def _read(rel: str) -> str:
    return (PROJECT_ROOT / rel).read_text(encoding="utf-8")


def _exists(rel: str) -> bool:
    return (PROJECT_ROOT / rel).exists()


# ── test class ────────────────────────────────────────────────────────────────


class TestRepoLayoutMd(unittest.TestCase):
    """Group G — docs/REPO_LAYOUT.md marker file."""

    def test_57_repo_layout_md_exists(self):
        self.assertTrue(_exists("docs/REPO_LAYOUT.md"))

    def test_58_repo_layout_md_contains_active(self):
        self.assertIn("active", _read("docs/REPO_LAYOUT.md").lower())

    def test_59_repo_layout_md_contains_legacy(self):
        self.assertIn("legacy", _read("docs/REPO_LAYOUT.md").lower())

    def test_60_repo_layout_md_references_core(self):
        self.assertIn("core/", _read("docs/REPO_LAYOUT.md"))

    def test_61_repo_layout_md_references_launcher(self):
        self.assertIn("launcher/", _read("docs/REPO_LAYOUT.md"))

    def test_62_repo_layout_md_references_nodes(self):
        self.assertIn("nodes/", _read("docs/REPO_LAYOUT.md"))

    def test_63_repo_layout_md_references_status_board_v2(self):
        self.assertIn("status_board_v2", _read("docs/REPO_LAYOUT.md"))

    def test_64_repo_layout_md_references_desktop_presence_runtime(self):
        self.assertIn("DesktopPresenceRuntime", _read("docs/REPO_LAYOUT.md"))


class TestStatusBoardV2Removed(unittest.TestCase):
    """Group H —— 终端状态板 windows_client/status_board_v2/ 已随面板收敛删除。

    原为 TestActiveSurfaceMd，钉的是该表层的 ACTIVE_SURFACE.md 标记文件存在、
    内容含 ACTIVE / canonical / projection 端点。表层整包退场后，四条断言翻成
    一条"目录不得复活"——与本文件里 dashboard 等已退役表层同款体例。
    """

    def test_65_status_board_v2_dir_is_gone(self):
        self.assertFalse(_exists("windows_client/status_board_v2"))

    def test_65b_react_panel_dir_exists(self):
        """收敛的另一半：唯一表层必须真的在。

        只钉"旧的没了"是不够的——那样把两个目录同时删掉也能全绿。这条钉住
        接替者确实存在，两条合起来才描述"收敛"而不只是"删除"。
        """
        self.assertTrue(_exists("electron/renderer/panel"))


class TestLegacyTransitionMd(unittest.TestCase):
    """Group I — enhancements/LEGACY_TRANSITION.md marker."""

    def test_69_legacy_transition_md_exists(self):
        self.assertTrue(_exists("enhancements/LEGACY_TRANSITION.md"))

    def test_70_legacy_transition_md_contains_transitional(self):
        self.assertIn("TRANSITIONAL", _read("enhancements/LEGACY_TRANSITION.md"))

    def test_71_legacy_transition_md_contains_legacy(self):
        self.assertIn("LEGACY", _read("enhancements/LEGACY_TRANSITION.md"))

    def test_72_legacy_transition_md_references_hard_disabled(self):
        content = _read("enhancements/LEGACY_TRANSITION.md").lower()
        self.assertIn("hard-disabled", content)


class TestLegacyPathsRegistration(unittest.TestCase):
    """Group J — legacy_paths.py PR-8-layout registrations."""

    def _get_registry(self):
        mod_name = "core.orchestration_authority.legacy_paths"
        if mod_name in sys.modules:
            del sys.modules[mod_name]
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        return importlib.import_module(mod_name)

    def test_73_legacy_paths_has_pr8_layout_entries(self):
        content = _read("core/orchestration_authority/legacy_paths.py")
        self.assertIn("PR-8-layout", content)

    def test_74_legacy_paths_registers_enhancements_run_ui(self):
        mod = self._get_registry()
        self.assertIn(
            "enhancements.clients.windows_client.run_ui",
            mod.LEGACY_PATH_REGISTRY,
        )


if __name__ == "__main__":
    unittest.main()
