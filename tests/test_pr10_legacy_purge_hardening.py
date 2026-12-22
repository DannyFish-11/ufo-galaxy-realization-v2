#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr10_legacy_purge_hardening.py
==========================================

PR-10 — Final Legacy Purge and Baseline Hardening tests.

Validates the purge and hardening decisions from the 10-PR cleanup
sequence.  All tests are self-contained (no live servers, no real
devices, no imports of heavyweight optional dependencies).

Test classes
------------
  1. TestLegacyPurgeRegistry
       The ``core.legacy_purge_registry`` module is importable and
       contains a coherent, non-empty registry with the expected fields.

  2. TestStartGalaxyHardening
       ``start_galaxy.py`` no longer contains the dead ``_start_desktop()``
       function or the dead ``run_ui.py`` call-site; the PR-10 LEGACY
       WRAPPER guard comment is present; the deprecation message is updated.

  3. TestStartL4Hardening
       ``start_l4.py`` carries the expected deprecation warning and does
       not start L4 logic directly; it delegates to ``unified_launcher``.

  4. TestHardDisabledStubsUnchanged
       Regression guard: the windows_client hard-disabled stubs still
       raise ``RuntimeError`` on import (no accidental re-enablement).

  5. TestRunUiStillHardDisabled
       Regression guard: ``enhancements/clients/windows_client/run_ui.py``
       still raises ``RuntimeError`` on import.

  6. TestLegacyMarkerFiles
       Marker files (``LEGACY_SURFACE.md``, ``LEGACY_WRAPPER.txt``) exist
       where the purge registry says they should.

  7. TestPurgeRegistrySummary
       ``purge_registry_summary()`` returns a well-formed dict with all
       expected keys.

  8. TestDocumentationPresent
       ``docs/LEGACY_PURGE_HARDENING.md`` exists and contains the required
       section headings.

  9. TestValidateRuntimeScriptUpdated
       ``scripts/validate_runtime.py`` references the purge-hardening
       checks (regression guard against accidentally stripping them).

 10. TestArchitectureBaselineUpdated
       ``docs/ARCHITECTURE_BASELINE.md`` references PR-10 as the
       consolidation source.
"""

from __future__ import annotations

import importlib
import os
import pathlib
import sys
import warnings

import pytest

_ROOT = pathlib.Path(__file__).parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


# ===========================================================================
# Helpers
# ===========================================================================


def _file_text(rel_path: str) -> str:
    """Return the text of *rel_path* (relative to repo root)."""
    return (_ROOT / rel_path).read_text(encoding="utf-8")


def _import_raises_runtime_error(module_name: str) -> bool:
    """Return True if *module_name* is hard-disabled(桩抛 RuntimeError)
    or fully removed(ModuleNotFoundError)——两种都是"不可用"终态;
    部分退役模块已从桩演进为彻底删除(如 windows_client.main)。"""
    if module_name in sys.modules:
        del sys.modules[module_name]
    try:
        importlib.import_module(module_name)
        return False
    except (RuntimeError, ModuleNotFoundError):
        return True
    except Exception:
        return False


# ===========================================================================
# 1. TestLegacyPurgeRegistry
# ===========================================================================


# ===========================================================================
# 2. TestStartGalaxyFullyRemoved
# ===========================================================================


class TestStartGalaxyFullyRemoved:
    """start_galaxy.py has been fully removed; canonical entry is main.py."""

    def test_file_does_not_exist(self):
        assert not (_ROOT / "start_galaxy.py").exists(), (
            "start_galaxy.py must not exist — it has been permanently removed. "
            "Use 'python main.py' or 'python unified_launcher.py' instead."
        )

    def test_canonical_entry_main_py_exists(self):
        assert (_ROOT / "main.py").exists(), "main.py (authoritative startup entry) must still exist"

    def test_the_retired_launcher_bodies_are_gone(self):
        """四个启动器本体已随统一删除；``main.py`` 是唯一入口。

        这条原本断言 ``unified_launcher.py`` **必须存在**（当时它与 main.py 并列
        算"权威入口"）。启动器统一（docs/LAUNCHER_UNIFICATION_PLAN.md 第 8 步）之后
        编排搬进 ``launcher/services.py``，本体删除 —— 要素一条没丢，逐条对照见
        ``launcher/doctor.py`` 的 PRESERVED_ELEMENTS。
        """
        assert (_ROOT / "launcher" / "services.py").exists(), "服务编排实现体必须存在"
        for name in ("unified_launcher.py", "launch_desktop.py", "system_manager.py", "install.py"):
            assert not (_ROOT / name).exists(), f"{name} 已退役，请用 python main.py"


# ===========================================================================
# 3. TestStartL4FullyRemoved
# ===========================================================================


class TestStartL4FullyRemoved:
    """start_l4.py has been fully removed; canonical entry is main.py."""

    def test_file_does_not_exist(self):
        assert not (_ROOT / "start_l4.py").exists(), (
            "start_l4.py must not exist — it has been permanently removed. "
            "Use 'python main.py' or 'python unified_launcher.py' instead."
        )


# ===========================================================================
# 4. TestHardDisabledStubsUnchanged
# ===========================================================================


class TestHardDisabledStubsUnchanged:
    """Regression: windows_client hard-disabled stubs still raise RuntimeError."""

    @pytest.mark.parametrize(
        "module_name",
        [
            "windows_client.client",
            "windows_client.ui_sidebar",
            "windows_client.desktop_automation",
            "windows_client.windows_mcp_server",
            "windows_client.main",
            "windows_client.windows_client_integrated",
            "windows_client.key_listener",
        ],
    )
    def test_module_still_hard_disabled(self, module_name):
        assert _import_raises_runtime_error(
            module_name
        ), f"{module_name} must still raise RuntimeError on import (hard-disabled stub)"


# ===========================================================================
# 5. TestRunUiStillHardDisabled
# ===========================================================================


class TestRunUiStillHardDisabled:
    """Regression: enhancements run_ui.py still raises RuntimeError."""

    def test_run_ui_still_hard_disabled(self):
        assert _import_raises_runtime_error(
            "enhancements.clients.windows_client.run_ui"
        ), "enhancements/clients/windows_client/run_ui.py must still be hard-disabled"


# ===========================================================================
# 6. TestLegacyMarkerFiles
# ===========================================================================


class TestLegacyMarkerFiles:
    """Legacy marker files exist at expected locations."""

    def test_dashboard_legacy_surface_md(self):
        # 终态:dashboard/ 已按 ui_surface_authority 的 DELETED 注册整体删除
        # (用户裁决),过渡期标记文件随目录一并退役,不得复活。
        assert not (_ROOT / "dashboard").exists()

    def test_dashboard_frontend_legacy_surface_md(self):
        assert not (_ROOT / "dashboard" / "frontend").exists()

    def test_status_board_v2_dir_is_gone(self):
        # 面板表层收敛:终端状态板整包删除,其 ACTIVE_SURFACE.md 标记随之退役,
        # 与上面 dashboard 两条同款——表层退场后断言翻成"不得复活"。
        assert not (_ROOT / "windows_client" / "status_board_v2").exists()

    def test_enhancements_legacy_transition_md(self):
        assert (_ROOT / "enhancements" / "LEGACY_TRANSITION.md").exists()

    def test_windows_client_legacy_dir_exists(self):
        assert (
            _ROOT / "windows_client" / "_legacy"
        ).is_dir(), "windows_client/_legacy/ directory must exist (PR-3 isolation)"


# ===========================================================================
# 7. TestPurgeRegistrySummary
# ===========================================================================


# ===========================================================================
# 8. TestDocumentationPresent
# ===========================================================================


class TestDocumentationPresent:
    """docs/LEGACY_PURGE_HARDENING.md exists with required section headings."""

    def _doc(self) -> str:
        path = _ROOT / "docs" / "LEGACY_PURGE_HARDENING.md"
        assert path.exists(), "docs/LEGACY_PURGE_HARDENING.md must exist"
        return path.read_text(encoding="utf-8")

    def test_file_exists(self):
        assert (_ROOT / "docs" / "LEGACY_PURGE_HARDENING.md").exists()

    def test_has_pr10_heading(self):
        assert "PR-10" in self._doc()

    def test_has_purge_section(self):
        doc = self._doc()
        assert "Purge Decisions" in doc or "purge" in doc.lower()

    def test_mentions_start_desktop_removal(self):
        assert "_start_desktop" in self._doc()

    def test_mentions_run_ui(self):
        assert "run_ui" in self._doc()

    def test_mentions_active_windows_direction(self):
        doc = self._doc()
        assert "status_board_v2" in doc

    def test_mentions_legacy_purge_registry(self):
        assert "legacy_purge_registry" in self._doc()


# ===========================================================================
# 9. TestValidateRuntimeScriptUpdated
# ===========================================================================


class TestValidateRuntimeScriptUpdated:
    """scripts/validate_runtime.py exists and is a functioning script."""

    def test_file_exists(self):
        assert (_ROOT / "scripts" / "validate_runtime.py").exists()

    def test_references_architecture_baseline(self):
        text = _file_text("scripts/validate_runtime.py")
        assert "ARCHITECTURE_BASELINE" in text

    def test_references_maintainer_runbook(self):
        text = _file_text("scripts/validate_runtime.py")
        assert "MAINTAINER_RUNBOOK" in text

    def test_references_unified_launcher(self):
        text = _file_text("scripts/validate_runtime.py")
        assert "unified_launcher" in text


# ===========================================================================
# 10. TestArchitectureBaselineUpdated
# ===========================================================================


class TestArchitectureBaselineUpdated:
    """docs/ARCHITECTURE_BASELINE.md references PR-010 as consolidation source."""

    def test_file_exists(self):
        assert (_ROOT / "docs" / "ARCHITECTURE_BASELINE.md").exists()

    def test_references_pr010(self):
        text = _file_text("docs/ARCHITECTURE_BASELINE.md")
        assert "PR-010" in text or "PR-10" in text, (
            "docs/ARCHITECTURE_BASELINE.md must reference PR-010/PR-10 " "as the consolidation pass"
        )

    def test_authority_chain_present(self):
        text = _file_text("docs/ARCHITECTURE_BASELINE.md")
        assert "DesktopPresenceRuntime" in text
        assert "OpenClawd" in text

    def test_projection_policy_present(self):
        text = _file_text("docs/ARCHITECTURE_BASELINE.md")
        assert "status_board_v2" in text or "projection" in text.lower()
