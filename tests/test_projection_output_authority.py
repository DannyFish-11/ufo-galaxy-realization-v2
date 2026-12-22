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
