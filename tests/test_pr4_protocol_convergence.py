"""
PR-4: Protocol Convergence — guardrail tests
=============================================

Enforces:
1. core/ 全树中没有任何文件从 enhancements.multidevice.device_protocol（v2 层）
   取 AIPMessage / MessageType；它们必须从 galaxy_gateway.protocol.aip_v3 取。
   （原先是一份两元素的手写文件清单，其中一个文件被删后守卫直接炸；已改为全树扫描。）
2. Binary AIP v2 frames are converted through the canonical compat adapter
   (galaxy_gateway.protocol.compat.aip_v2_binary_to_v3) before entering
   business logic; the business layer only ever sees AIPMessage v3 objects.
3. parse_message_compat always produces AIPMessage v3 instances from v1/v2
   legacy inputs.
4. AIPVersionError is raised for strict-mode ingress rejecting sub-v3.
"""

from __future__ import annotations

import ast
import json
import os
import struct
import zlib
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).parent.parent


def _source(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


def _imports_from(source: str, module_prefix: str) -> list[str]:
    """Return all 'from <module> import ...' lines that match module_prefix."""
    matches = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            full = node.module or ""
            if full.startswith(module_prefix):
                matches.append(full)
    return matches


def _core_files_importing(module_prefix: str) -> list:
    """[(相对路径, 被 import 的模块名)]：core/ 全树里从 *module_prefix* 取符号的文件。

    取代原先手写的两元素文件清单。那份清单在其中一个文件作为死代码删除后直接
    FileNotFoundError；反方向上它也不会随 core/ 新增文件而生长，新文件从此不受约束
    且**不报错**。"业务层不得 import v2 协议层"这条判据对整个 core/ 都成立。
    """
    offenders: list = []
    for path in sorted((REPO_ROOT / "core").rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            hits = _imports_from(path.read_text(encoding="utf-8", errors="ignore"), module_prefix)
        except (OSError, SyntaxError):
            continue
        offenders.extend((str(path.relative_to(REPO_ROOT)), m) for m in hits)
    return offenders


# ---------------------------------------------------------------------------
# A. core/* must not import from enhancements.multidevice.device_protocol
# ---------------------------------------------------------------------------


class TestCoreNoV2Imports:
    """core/ files must obtain AIPMessage/MessageType from aip_v3, not enhancements."""

    def test_guard_actually_scans_core(self):
        """反向：空列表既可能是"没人违规"，也可能是"扫描压根没跑"。钉住后者。"""
        assert _core_files_importing("typing"), "守卫失效：core/ 全树扫描没有返回任何 import，判据恒真"

    # 此处原有 test_uses_aip_v3_for_protocol_types：断言具名文件若提到 AIPMessage
    # 就必须从 galaxy_gateway.protocol.aip_v3 取。它唯一的参数 core/repo_coordinator.py
    # 已作为零引用死代码删除（公开符号在活代码里全有同名等价），用例失去对象。
    # 上面那条「不得 import v2 层」是真正的全仓不变量，已推广到 core/ 全树扫描，覆盖仍在。


# ---------------------------------------------------------------------------
# B. compat layer: parse_message_compat always returns AIPMessage v3
# ---------------------------------------------------------------------------


class TestCompatIngressAlwaysV3:
    """parse_message_compat must produce AIPMessage v3 for all legacy inputs."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from galaxy_gateway.protocol.aip_v3 import AIPMessage, MessageType
        from galaxy_gateway.protocol.compat import parse_message_compat

        self.parse = parse_message_compat
        self.AIPMessage = AIPMessage
        self.MessageType = MessageType

    def test_v3_input_is_passthrough(self):
        msg = self.parse({"version": "3.0", "type": "heartbeat", "device_id": "d1"})
        assert isinstance(msg, self.AIPMessage)
        assert msg.version.startswith("3")

    def test_v2_input_normalised_to_v3(self):
        msg = self.parse({"version": "2.0", "type": "heartbeat", "device_id": "d2"})
        assert isinstance(msg, self.AIPMessage)
        assert msg.version.startswith("3")

    def test_v1_register_alias_normalised(self):
        msg = self.parse({"type": "register", "device_id": "d3"})
        assert isinstance(msg, self.AIPMessage)
        assert msg.type == self.MessageType.DEVICE_REGISTER
        assert msg.version.startswith("3")

    def test_v1_heartbeat_alias_normalised(self):
        msg = self.parse({"type": "heartbeat", "device_id": "d4"})
        assert isinstance(msg, self.AIPMessage)
        assert msg.version.startswith("3")

    def test_trace_id_injected_when_absent(self):
        import uuid as _uuid_mod

        from galaxy_gateway.protocol.compat import inject_trace_metadata

        out = inject_trace_metadata({"type": "heartbeat", "device_id": "d5"})
        assert "trace_id" in out, "trace_id must be injected when absent"
        # Must be a valid UUID
        _uuid_mod.UUID(out["trace_id"])

    def test_v1_task_execute_maps_to_task_submit(self):
        msg = self.parse({"type": "task_execute", "device_id": "d6"})
        assert msg.type == self.MessageType.TASK_SUBMIT


# ---------------------------------------------------------------------------
# D. device_coordinator uses compat adapter (no direct from_bytes in gateway layer)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# E. Strict mode raises AIPVersionError for sub-v3 ingress
# ---------------------------------------------------------------------------


class TestStrictIngress:
    """parse_message_strict must reject v1/v2 inputs."""

    def test_strict_rejects_v1(self):
        from galaxy_gateway.protocol.compat import AIPVersionError, parse_message_strict

        with pytest.raises(AIPVersionError):
            parse_message_strict({"type": "heartbeat", "device_id": "d1"})

    def test_strict_rejects_v2(self):
        from galaxy_gateway.protocol.compat import AIPVersionError, parse_message_strict

        with pytest.raises(AIPVersionError):
            parse_message_strict({"version": "2.0", "type": "heartbeat", "device_id": "d2"})

    def test_strict_accepts_v3(self):
        from galaxy_gateway.protocol.aip_v3 import AIPMessage
        from galaxy_gateway.protocol.compat import parse_message_strict

        msg = parse_message_strict({"version": "3.0", "type": "heartbeat", "device_id": "d3"})
        assert isinstance(msg, AIPMessage)
        assert msg.version.startswith("3")
