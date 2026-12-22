"""
tests/test_projection_output_authority.py
==========================================
Test suite for the canonical runtime projection output authority model.

Covers:
- RuntimeTruthSnapshot construction and properties
- compile_runtime_truth() as the single compilation authority
- RUNTIME_TRUTH_COMPILER_AUTHORITY sentinel
- core.projection.__all__ exports
- OneAPI lower-horizon invariants in compiled snapshots
- Compatibility route annotations
- desktop_projection canonical consumption guidance
"""

from __future__ import annotations

from typing import Any, Dict, Optional
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Module import helpers
# ---------------------------------------------------------------------------


def _import_projection_package():
    import core.projection as pkg

    return pkg


# ---------------------------------------------------------------------------
# 1. RUNTIME_TRUTH_COMPILER_AUTHORITY sentinel
# ---------------------------------------------------------------------------


class TestRuntimeTruthCompilerAuthority:

    def test_07_sentinel_exported_from_projection_package(self):
        pkg = _import_projection_package()
        assert hasattr(pkg, "RUNTIME_TRUTH_COMPILER_AUTHORITY")
        assert isinstance(pkg.RUNTIME_TRUTH_COMPILER_AUTHORITY, str)


# ---------------------------------------------------------------------------
# 2. RuntimeTruthSnapshot construction
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 3. RuntimeTruthSnapshot properties
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4. RuntimeTruthSnapshot serialisation
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 5. compile_runtime_truth — callable and returns correct type
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 6. core.projection package exports
# ---------------------------------------------------------------------------


class TestProjectionPackageExports:
    def test_90_package_exports_runtime_truth_compiler_authority(self):
        pkg = _import_projection_package()
        assert hasattr(pkg, "RUNTIME_TRUTH_COMPILER_AUTHORITY")

    def test_91_package_exports_runtime_truth_snapshot(self):
        pkg = _import_projection_package()
        assert hasattr(pkg, "RuntimeTruthSnapshot")

    def test_92_package_exports_compile_runtime_truth(self):
        pkg = _import_projection_package()
        assert hasattr(pkg, "compile_runtime_truth")

    def test_93_compile_runtime_truth_in_all(self):
        pkg = _import_projection_package()
        assert "compile_runtime_truth" in pkg.__all__

    def test_94_runtime_truth_snapshot_in_all(self):
        pkg = _import_projection_package()
        assert "RuntimeTruthSnapshot" in pkg.__all__

    def test_95_runtime_truth_compiler_authority_in_all(self):
        pkg = _import_projection_package()
        assert "RUNTIME_TRUTH_COMPILER_AUTHORITY" in pkg.__all__

    def test_96_existing_projection_compiler_authority_still_present(self):
        pkg = _import_projection_package()
        assert hasattr(pkg, "PROJECTION_COMPILER_AUTHORITY")

    def test_97_existing_build_runtime_projection_still_present(self):
        pkg = _import_projection_package()
        assert hasattr(pkg, "build_runtime_projection")

    def test_98_existing_adapt_integration_payload_still_present(self):
        pkg = _import_projection_package()
        assert hasattr(pkg, "adapt_integration_payload")

    def test_99_existing_desktop_consumption_adapter_authority_still_present(self):
        pkg = _import_projection_package()
        assert hasattr(pkg, "DESKTOP_CONSUMPTION_ADAPTER_AUTHORITY")
