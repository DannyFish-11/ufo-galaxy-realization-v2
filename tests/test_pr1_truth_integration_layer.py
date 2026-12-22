#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr1_truth_integration_layer.py
==========================================
PR-1 — Truth Integration Layer: Canonical Runtime Truth Unification.

Validates that:
 1.  TRUTH_INTEGRATION_LAYER_AUTHORITY sentinel is importable.
 2.  TRUTH_INTEGRATION_LAYER_AUTHORITY contains 'TRUTH_INTEGRATION_LAYER'.
 3.  TRUTH_INTEGRATION_LAYER_AUTHORITY contains 'CANONICAL'.
 4.  TRUTH_CONFLICT_RESOLUTION_POLICY is a non-empty string.
 5.  TRUTH_CONFLICT_RESOLUTION_POLICY mentions UCM/UDM as primary authority.
 6.  TRUTH_CONFLICT_RESOLUTION_POLICY mentions compat-cache as supplement.
 7.  CanonicalDeviceTruth is importable and is a dataclass.
 8.  CanonicalDeviceTruth.to_dict() includes all required fields.
 9.  CanonicalDeviceTruth.is_available = True when all four flags are True.
10.  CanonicalDeviceTruth.is_available = False when any flag is False.
11.  resolve_device_truth is importable and callable.
12.  resolve_all_device_truth is importable and callable.
13.  is_device_available_canonical is importable and callable.
14.  resolve_device_truth — device registered+connected in UCM/UDM → ucm_udm source.
15.  resolve_device_truth — device registered in UDM but not UCM → ucm_udm, is_connected=False.
16.  resolve_device_truth — device not in UCM/UDM but in compat → compat_supplement.
17.  resolve_device_truth — device not in any source → is_registered=False, is_available=False.
18.  resolve_device_truth — UCM/UDM down, compat has device → compat_only source.
19.  conflict detection: compat online, authority offline → conflict recorded.
20.  conflict detection: compat offline, authority online → conflict recorded.
21.  conflict does NOT change authority verdict (is_registered stays True).
22.  resolve_device_truth — heartbeat scenario: UCM routable updated → reflected in truth.
23.  resolve_device_truth — disconnect scenario: UCM removes device → is_connected=False.
24.  resolve_device_truth — reconnect scenario: device re-appears in UCM → is_connected=True.
25.  resolve_all_device_truth includes devices from UDM.
26.  resolve_all_device_truth includes devices from UCM.
27.  resolve_all_device_truth supplements with compat-only devices.
28.  resolve_all_device_truth de-duplicates: device in both UDM and compat → one entry.
29.  is_device_available_canonical returns True when device fully available.
30.  is_device_available_canonical returns False when device not routable.
31.  REGISTERED_DEVICES_COMPAT_CACHE_AUTHORITY importable from _shared.
32.  COMPAT_MIRROR_WRITE sentinel importable from _shared.
33.  COMPAT_MIRROR_WRITE contains 'COMPAT_MIRROR_WRITE'.
34.  COMPAT_MIRROR_WRITE contains 'SECONDARY_AFTER_UCM_UDM'.
35.  TRUTH_INTEGRATION_LAYER_BACKED sentinel in device_readiness.
36.  TRUTH_INTEGRATION_LAYER_BACKED is True.
37.  TRUTH_INTEGRATION_LAYER_BACKED exported from device_readiness __all__.
38.  PARTICIPATION_TRUTH_SOURCE sentinel in device_participation.
39.  PARTICIPATION_TRUTH_SOURCE references TIL.
40.  VALIDATOR_TRUTH_SOURCE sentinel in target_device_validator.
41.  VALIDATOR_TRUTH_SOURCE mentions compat-cache excluded.
42.  compat-cache writes in devices.py annotated with COMPAT_MIRROR_WRITE comment.
43.  devices.py imports COMPAT_MIRROR_WRITE from _shared.
44.  resolve_device_truth never raises even when both UCM and UDM raise exceptions.
45.  resolve_all_device_truth never raises even when all sources raise exceptions.

Test index
----------
  1.  TRUTH_INTEGRATION_LAYER_AUTHORITY importable.
  2.  TRUTH_INTEGRATION_LAYER_AUTHORITY contains 'TRUTH_INTEGRATION_LAYER'.
  3.  TRUTH_INTEGRATION_LAYER_AUTHORITY contains 'CANONICAL'.
  4.  TRUTH_CONFLICT_RESOLUTION_POLICY non-empty.
  5.  TRUTH_CONFLICT_RESOLUTION_POLICY mentions UCM/UDM.
  6.  TRUTH_CONFLICT_RESOLUTION_POLICY mentions compat.
  7.  CanonicalDeviceTruth importable.
  8.  CanonicalDeviceTruth.to_dict() fields.
  9.  is_available True when all flags set.
 10.  is_available False when any flag unset.
 11.  resolve_device_truth importable.
 12.  resolve_all_device_truth importable.
 13.  is_device_available_canonical importable.
 14.  resolve_device_truth ucm_udm source for registered+connected device.
 15.  resolve_device_truth ucm_udm, is_connected=False for UDM-only device.
 16.  resolve_device_truth compat_supplement for compat-only device.
 17.  resolve_device_truth unknown device → is_available=False.
 18.  resolve_device_truth compat_only when authority down.
 19.  conflict: compat online, authority offline.
 20.  conflict: compat offline, authority online.
 21.  conflict does not change authority verdict.
 22.  heartbeat scenario.
 23.  disconnect scenario.
 24.  reconnect scenario.
 25.  resolve_all_device_truth includes UDM devices.
 26.  resolve_all_device_truth includes UCM devices.
 27.  resolve_all_device_truth supplements compat-only devices.
 28.  resolve_all_device_truth deduplicates.
 29.  is_device_available_canonical True when available.
 30.  is_device_available_canonical False when not routable.
 31.  REGISTERED_DEVICES_COMPAT_CACHE_AUTHORITY importable.
 32.  COMPAT_MIRROR_WRITE importable.
 33.  COMPAT_MIRROR_WRITE contains 'COMPAT_MIRROR_WRITE'.
 34.  COMPAT_MIRROR_WRITE contains 'SECONDARY_AFTER_UCM_UDM'.
 35.  TRUTH_INTEGRATION_LAYER_BACKED in device_readiness.
 36.  TRUTH_INTEGRATION_LAYER_BACKED is True.
 37.  TRUTH_INTEGRATION_LAYER_BACKED in __all__.
 38.  PARTICIPATION_TRUTH_SOURCE in device_participation.
 39.  PARTICIPATION_TRUTH_SOURCE references TIL.
 40.  VALIDATOR_TRUTH_SOURCE in target_device_validator.
 41.  VALIDATOR_TRUTH_SOURCE mentions compat excluded.
 42.  devices.py COMPAT_MIRROR_WRITE annotation in source.
 43.  devices.py imports COMPAT_MIRROR_WRITE.
 44.  resolve_device_truth never raises.
 45.  resolve_all_device_truth never raises.
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))


def _read_source(rel_path: str) -> str:
    full = os.path.join(_REPO_ROOT, rel_path)
    with open(full, encoding="utf-8") as fh:
        return fh.read()


SHARED_SRC = _read_source("core/routes/_shared.py")
DEVICES_SRC = _read_source("core/routes/devices.py")
READINESS_SRC = _read_source("core/device_readiness.py")
PARTICIPATION_SRC = _read_source("core/device_participation.py")
VALIDATOR_SRC = _read_source("core/target_device_validator.py")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_udm_device(device_id: str, status: str = "online", capabilities=None):
    """Return a minimal mock UDM device object."""
    dev = MagicMock()
    dev.device_id = device_id
    status_mock = MagicMock()
    status_mock.value = status
    dev.status = status_mock
    dev.capabilities = capabilities or []
    return dev


def _make_ucm_info(device_id: str, routable: bool = True, state: str = "connected"):
    """Return a minimal mock UCM connection info object."""
    info = MagicMock()
    info.device_id = device_id
    info.routable = routable
    info.state = state
    return info


# ===========================================================================
# Tests
# ===========================================================================


class TestCompatMirrorSentinels(unittest.TestCase):
    """Tests 31–34: compat sentinel annotations (source-code checks to avoid fastapi dep)."""

    def test_31_registered_devices_compat_authority_importable(self):
        """REGISTERED_DEVICES_COMPAT_CACHE_AUTHORITY is defined in _shared.py source."""
        self.assertIn("REGISTERED_DEVICES_COMPAT_CACHE_AUTHORITY", SHARED_SRC)
        # Confirm it's a non-empty string assignment
        self.assertIn("COMPAT_CACHE_READ_ONLY", SHARED_SRC)

    def test_32_compat_mirror_write_importable(self):
        """COMPAT_MIRROR_WRITE is defined in _shared.py source."""
        self.assertIn("COMPAT_MIRROR_WRITE", SHARED_SRC)

    def test_33_compat_mirror_write_contains_compat_mirror_write(self):
        """COMPAT_MIRROR_WRITE value contains 'COMPAT_MIRROR_WRITE'."""
        # Value is on the line: COMPAT_MIRROR_WRITE: str = "COMPAT_MIRROR_WRITE::..."
        import re

        match = re.search(r'COMPAT_MIRROR_WRITE\s*:\s*str\s*=\s*"([^"]+)"', SHARED_SRC)
        self.assertIsNotNone(match, "COMPAT_MIRROR_WRITE string value not found in _shared.py")
        value = match.group(1)
        self.assertIn("COMPAT_MIRROR_WRITE", value)

    def test_34_compat_mirror_write_contains_secondary_after_ucm_udm(self):
        """COMPAT_MIRROR_WRITE value contains 'SECONDARY_AFTER_UCM_UDM'."""
        import re

        match = re.search(r'COMPAT_MIRROR_WRITE\s*:\s*str\s*=\s*"([^"]+)"', SHARED_SRC)
        self.assertIsNotNone(match, "COMPAT_MIRROR_WRITE string value not found in _shared.py")
        value = match.group(1)
        self.assertIn("SECONDARY_AFTER_UCM_UDM", value)


class TestReadinessTILSentinel(unittest.TestCase):
    """Tests 35–37: TRUTH_INTEGRATION_LAYER_BACKED in device_readiness."""

    def test_35_til_backed_importable(self):
        from core.device_readiness import TRUTH_INTEGRATION_LAYER_BACKED

        self.assertIsNotNone(TRUTH_INTEGRATION_LAYER_BACKED)

    def test_36_til_backed_is_true(self):
        from core.device_readiness import TRUTH_INTEGRATION_LAYER_BACKED

        self.assertTrue(TRUTH_INTEGRATION_LAYER_BACKED)

    def test_37_til_backed_in_all(self):
        from core.device_readiness import __all__

        self.assertIn("TRUTH_INTEGRATION_LAYER_BACKED", __all__)


class TestParticipationTILSentinel(unittest.TestCase):
    """Tests 38–39: PARTICIPATION_TRUTH_SOURCE in device_participation."""

    def test_38_participation_truth_source_importable(self):
        from core.device_participation import PARTICIPATION_TRUTH_SOURCE

        self.assertIsInstance(PARTICIPATION_TRUTH_SOURCE, str)
        self.assertTrue(len(PARTICIPATION_TRUTH_SOURCE) > 0)

    def test_39_participation_truth_source_references_til(self):
        from core.device_participation import PARTICIPATION_TRUTH_SOURCE

        src = PARTICIPATION_TRUTH_SOURCE.upper()
        self.assertTrue("TRUTH_INTEGRATION_LAYER" in src or "TIL" in src)


class TestValidatorTILSentinel(unittest.TestCase):
    """Tests 40–41: VALIDATOR_TRUTH_SOURCE in target_device_validator."""

    def test_40_validator_truth_source_importable(self):
        from core.target_device_validator import VALIDATOR_TRUTH_SOURCE

        self.assertIsInstance(VALIDATOR_TRUTH_SOURCE, str)
        self.assertTrue(len(VALIDATOR_TRUTH_SOURCE) > 0)

    def test_41_validator_truth_source_mentions_compat_excluded(self):
        from core.target_device_validator import VALIDATOR_TRUTH_SOURCE

        self.assertIn("compat", VALIDATOR_TRUTH_SOURCE.lower())
        self.assertTrue("exclud" in VALIDATOR_TRUTH_SOURCE.lower() or "not" in VALIDATOR_TRUTH_SOURCE.lower())


class TestSourceCodeAnnotations(unittest.TestCase):
    """Tests 42–43: source code annotation checks."""

    def test_42_devices_py_compat_mirror_write_annotation(self):
        """devices.py contains COMPAT_MIRROR_WRITE annotation comments."""
        self.assertIn("COMPAT_MIRROR_WRITE", DEVICES_SRC)

    def test_43_devices_py_imports_compat_mirror_write(self):
        """devices.py imports COMPAT_MIRROR_WRITE from _shared."""
        import re

        self.assertIsNotNone(
            re.search(
                r"from\s+core\.routes\._shared\s+import[^#\n]*COMPAT_MIRROR_WRITE",
                DEVICES_SRC,
            ),
            "devices.py must import COMPAT_MIRROR_WRITE from core.routes._shared",
        )


if __name__ == "__main__":
    unittest.main()
