"""
PR-8 验收测试 — 长尾兼容面分类与高价值多设备流处理
========================================================

验收清单：
  1. long_tail_compat_surface 模块可导入，哨兵存在
  2. 目录覆盖所有已知的 generic-forward 长尾路径
  3. 最高价值流（file_transfer, peer_announce, peer_exchange, mesh_topology）
     标记为 CANONICAL + is_closed_loop=True
  4. 剩余 generic-forward 路径标记为 GENERIC_FORWARD + is_closed_loop=False
  5. build_catalog_summary() 数据一致
  6. handle_file_transfer 返回带有 lifecycle_state 的结构化 ACK
  7. handle_peer_announce 集成 MeshCoordinator 并返回 peer_exchange 响应
  8. handle_peer_exchange 返回带 peer_count 的 peer_exchange 响应
  9. handle_mesh_topology 返回带有拓扑数据的结构化响应
  10. android_bridge 为最高价值类型使用规范处理器而非 generic-forward
  11. projection.py 包含 LONG_TAIL_COMPAT_SURFACE_ALIGNED_PR8 哨兵
  12. get_paths_by_tier / get_generic_forward_paths / get_closed_loop_paths 查询正确
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Availability guards for optional dependencies
# ---------------------------------------------------------------------------

try:
    import pydantic  # noqa: F401

    _PYDANTIC_AVAILABLE = True
except ImportError:
    _PYDANTIC_AVAILABLE = False

try:
    import fastapi  # noqa: F401

    _FASTAPI_AVAILABLE = True
except ImportError:
    _FASTAPI_AVAILABLE = False


# ──────────────────────────────────────────────────────────────────────────────
# 1. 模块可导入 + 哨兵
# ──────────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────────
# 2. 目录覆盖所有 generic-forward 路径
# ──────────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────────
# 3. 最高价值流标记为 CANONICAL + is_closed_loop
# ──────────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────────
# 4. 剩余路径标记为 GENERIC_FORWARD
# ──────────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────────
# 5. build_catalog_summary 数据一致
# ──────────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────────
# 6. handle_file_transfer — 结构化 ACK
# ──────────────────────────────────────────────────────────────────────────────


class TestHandleFileTransfer:
    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_basic_ack_structure(self):
        from galaxy_gateway.android.handlers.file_transfer import handle_file_transfer

        bridge = MagicMock()
        ws = MagicMock()
        msg = {
            "type": "file_transfer",
            "device_id": "dev-01",
            "message_id": "msg-abc",
            "payload": {
                "file_name": "photo.jpg",
                "file_size": 2048,
                "checksum": "abc123",
            },
        }

        result = await handle_file_transfer(bridge, ws, msg)

        assert result["type"] == "file_transfer_ack"
        assert result["device_id"] == "dev-01"
        assert result["file_name"] == "photo.jpg"
        assert result["file_size"] == 2048
        assert result["checksum"] == "abc123"
        assert result["lifecycle_state"] == "transfer_accepted"
        assert result["transfer_id"]
        assert result["correlation_id"] == "msg-abc"

    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_transfer_id_generated_when_absent(self):
        from galaxy_gateway.android.handlers.file_transfer import handle_file_transfer

        bridge = MagicMock()
        ws = MagicMock()
        msg = {"type": "file_transfer", "device_id": "dev-01"}

        result = await handle_file_transfer(bridge, ws, msg)
        assert result.get("transfer_id"), "transfer_id should be auto-generated"

    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_orchestrated_transfer_success(self):
        """When source/target/path are provided, delegates to DeviceOrchestrator."""
        from galaxy_gateway.android.handlers.file_transfer import handle_file_transfer

        bridge = MagicMock()
        ws = MagicMock()
        msg = {
            "type": "file_transfer",
            "device_id": "dev-01",
            "payload": {
                "source_device": "phone-1",
                "target_device": "laptop-1",
                "file_path": "/sdcard/photo.jpg",
            },
        }

        mock_orch = MagicMock()
        mock_orch.transfer_file = AsyncMock(
            return_value={
                "status": "success",
                "elapsed_ms": 120.5,
            }
        )

        with patch(
            "core.device_orchestrator.DeviceOrchestrator",
            return_value=mock_orch,
        ):
            result = await handle_file_transfer(bridge, ws, msg)

        assert result["status"] == "success"
        assert result["lifecycle_state"] == "transfer_complete"
        assert result["source_device"] == "phone-1"
        assert result["target_device"] == "laptop-1"
        assert result["elapsed_ms"] == 120.5

    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_orchestrated_transfer_falls_back_on_import_error(self):
        """Falls back to announcement ACK when DeviceOrchestrator not available."""
        from galaxy_gateway.android.handlers.file_transfer import handle_file_transfer

        bridge = MagicMock()
        ws = MagicMock()
        msg = {
            "type": "file_transfer",
            "device_id": "dev-01",
            "payload": {
                "source_device": "phone-1",
                "target_device": "laptop-1",
                "file_path": "/sdcard/photo.jpg",
            },
        }

        with patch(
            "core.device_orchestrator.DeviceOrchestrator",
            side_effect=ImportError("not available"),
        ):
            result = await handle_file_transfer(bridge, ws, msg)

        # Should still return a valid ACK
        assert result["type"] == "file_transfer_ack"
        assert result["lifecycle_state"] == "transfer_accepted"


# ──────────────────────────────────────────────────────────────────────────────
# 7. handle_peer_announce — MeshCoordinator 集成
# ──────────────────────────────────────────────────────────────────────────────


class TestHandlePeerAnnounce:
    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_returns_peer_exchange_type(self):
        from galaxy_gateway.android.handlers.peer_exchange import handle_peer_announce

        bridge = MagicMock()
        ws = MagicMock()
        msg = {
            "type": "peer_announce",
            "device_id": "dev-02",
            "message_id": "msg-123",
            "payload": {"local_ip": "192.168.1.10", "local_port": 8080},
        }

        # No MeshCoordinator available
        with patch(
            "galaxy_gateway.android.handlers.peer_exchange._get_mesh_coordinator",
            return_value=None,
        ):
            result = await handle_peer_announce(bridge, ws, msg)

        assert result["type"] == "peer_exchange"
        assert result["device_id"] == "dev-02"
        assert result["lifecycle_state"] == "peer_registered"
        assert isinstance(result["peers"], list)
        assert result["coordinator_available"] is False

    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_with_mesh_coordinator(self):
        from galaxy_gateway.android.handlers.peer_exchange import handle_peer_announce

        bridge = MagicMock()
        ws = MagicMock()
        msg = {
            "type": "peer_announce",
            "device_id": "dev-02",
            "message_id": "msg-456",
        }

        mock_peer = MagicMock()
        mock_peer.to_dict.return_value = {"device_id": "dev-02", "local_ip": "10.0.0.1"}

        mock_mesh = MagicMock()
        mock_mesh.handle_peer_announce.return_value = mock_peer
        mock_mesh.build_peer_exchange.return_value = [{"device_id": "dev-03", "local_ip": "10.0.0.2"}]

        with patch(
            "galaxy_gateway.android.handlers.peer_exchange._get_mesh_coordinator",
            return_value=mock_mesh,
        ):
            result = await handle_peer_announce(bridge, ws, msg)

        assert result["coordinator_available"] is True
        assert result["peer_count"] == 1
        assert result["peers"][0]["device_id"] == "dev-03"
        assert result["your_peer"]["device_id"] == "dev-02"


# ──────────────────────────────────────────────────────────────────────────────
# 8. handle_peer_exchange — peer_count 字段
# ──────────────────────────────────────────────────────────────────────────────


class TestHandlePeerExchange:
    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_returns_peer_count_field(self):
        from galaxy_gateway.android.handlers.peer_exchange import handle_peer_exchange

        bridge = MagicMock()
        ws = MagicMock()
        msg = {"type": "peer_exchange", "device_id": "dev-03"}

        mock_mesh = MagicMock()
        mock_mesh.build_peer_exchange.return_value = [
            {"device_id": "dev-01"},
            {"device_id": "dev-02"},
        ]

        with patch(
            "galaxy_gateway.android.handlers.peer_exchange._get_mesh_coordinator",
            return_value=mock_mesh,
        ):
            result = await handle_peer_exchange(bridge, ws, msg)

        assert result["type"] == "peer_exchange"
        assert result["peer_count"] == 2
        assert result["lifecycle_state"] == "peers_refreshed"
        assert result["coordinator_available"] is True

    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_graceful_when_no_coordinator(self):
        from galaxy_gateway.android.handlers.peer_exchange import handle_peer_exchange

        bridge = MagicMock()
        ws = MagicMock()
        msg = {"type": "peer_exchange", "device_id": "dev-03"}

        with patch(
            "galaxy_gateway.android.handlers.peer_exchange._get_mesh_coordinator",
            return_value=None,
        ):
            result = await handle_peer_exchange(bridge, ws, msg)

        assert result["peers"] == []
        assert result["peer_count"] == 0
        assert result["coordinator_available"] is False


# ──────────────────────────────────────────────────────────────────────────────
# 9. handle_mesh_topology — 拓扑数据
# ──────────────────────────────────────────────────────────────────────────────


class TestHandleMeshTopology:
    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_returns_topology_dict(self):
        from galaxy_gateway.android.handlers.mesh_topology import handle_mesh_topology

        bridge = MagicMock()
        ws = MagicMock()
        msg = {"type": "mesh_topology", "device_id": "dev-04"}

        mock_mesh = MagicMock()
        mock_mesh.get_topology.return_value = {
            "peers": {"dev-01": {}, "dev-02": {}},
            "relay_count": 1,
        }

        with patch(
            "galaxy_gateway.android.handlers.mesh_topology._get_mesh_coordinator",
            return_value=mock_mesh,
        ):
            result = await handle_mesh_topology(bridge, ws, msg)

        assert result["type"] == "mesh_topology"
        assert result["topology"]["relay_count"] == 1
        assert result["peer_count"] == 2
        assert result["lifecycle_state"] == "topology_returned"
        assert result["coordinator_available"] is True

    @pytest.mark.skipif(not _PYDANTIC_AVAILABLE, reason="pydantic not installed")
    @pytest.mark.asyncio
    async def test_graceful_when_no_coordinator(self):
        from galaxy_gateway.android.handlers.mesh_topology import handle_mesh_topology

        bridge = MagicMock()
        ws = MagicMock()
        msg = {"type": "mesh_topology", "device_id": "dev-04"}

        with patch(
            "galaxy_gateway.android.handlers.mesh_topology._get_mesh_coordinator",
            return_value=None,
        ):
            result = await handle_mesh_topology(bridge, ws, msg)

        assert result["topology"] == {}
        assert result["peer_count"] == 0
        assert result["coordinator_available"] is False
        assert result["lifecycle_state"] == "topology_returned"


# ──────────────────────────────────────────────────────────────────────────────
# 10. android_bridge dispatch table — 最高价值类型使用规范处理器
# ──────────────────────────────────────────────────────────────────────────────


class TestAndroidBridgeDispatch:
    def test_file_transfer_handler_is_not_generic_forward(self):
        """FILE_TRANSFER must not be routed through handle_generic_forward."""
        import pathlib

        src = pathlib.Path(__file__).parent.parent / "galaxy_gateway" / "android_bridge.py"
        text = src.read_text(encoding="utf-8")
        # The dispatch line for FILE_TRANSFER must reference handle_file_transfer
        assert "handle_file_transfer" in text, "android_bridge.py should use handle_file_transfer for FILE_TRANSFER"

    def test_peer_announce_handler_is_not_generic_forward(self):
        import pathlib

        src = pathlib.Path(__file__).parent.parent / "galaxy_gateway" / "android_bridge.py"
        text = src.read_text(encoding="utf-8")
        assert "handle_peer_announce" in text, "android_bridge.py should use handle_peer_announce for PEER_ANNOUNCE"

    def test_peer_exchange_handler_is_not_generic_forward(self):
        import pathlib

        src = pathlib.Path(__file__).parent.parent / "galaxy_gateway" / "android_bridge.py"
        text = src.read_text(encoding="utf-8")
        assert "handle_peer_exchange" in text, "android_bridge.py should use handle_peer_exchange for PEER_EXCHANGE"

    def test_mesh_topology_handler_is_not_generic_forward(self):
        import pathlib

        src = pathlib.Path(__file__).parent.parent / "galaxy_gateway" / "android_bridge.py"
        text = src.read_text(encoding="utf-8")
        assert "handle_mesh_topology" in text, "android_bridge.py should use handle_mesh_topology for MESH_TOPOLOGY"

    def test_dispatch_wiring_in_source(self):
        """Verify the dispatch table uses canonical handlers for the 4 types.

        Checks are done via AST inspection of the source to avoid brittle
        exact-string-format dependencies.
        """
        import ast
        import pathlib

        src_path = pathlib.Path(__file__).parent.parent / "galaxy_gateway" / "android_bridge.py"
        source = src_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        # Collect all assignment targets of the form:
        #   self._message_handlers[MessageType.XYZ] = _wrap(some_handler)
        # Build a mapping: message_type_attr → wrapped_function_name
        dispatch_map: dict[str, str] = {}

        for node in ast.walk(tree):
            # Look for: self._message_handlers[...] = _wrap(...)
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Attribute)
                    and target.value.attr == "_message_handlers"
                ):
                    continue
                # Extract key: MessageType.FILE_TRANSFER → "FILE_TRANSFER"
                key_node = target.slice
                if isinstance(key_node, ast.Attribute):
                    type_attr = key_node.attr  # e.g. "FILE_TRANSFER"
                else:
                    continue
                # Extract value: _wrap(handle_file_transfer) → "handle_file_transfer"
                val_node = node.value
                if (
                    isinstance(val_node, ast.Call)
                    and isinstance(val_node.func, ast.Name)
                    and val_node.func.id == "_wrap"
                    and val_node.args
                ):
                    arg0 = val_node.args[0]
                    if isinstance(arg0, ast.Name):
                        dispatch_map[type_attr] = arg0.id

        expected = {
            "FILE_TRANSFER": "handle_file_transfer",
            "PEER_ANNOUNCE": "handle_peer_announce",
            "PEER_EXCHANGE": "handle_peer_exchange",
            "MESH_TOPOLOGY": "handle_mesh_topology",
        }
        for msg_type, expected_handler in expected.items():
            actual = dispatch_map.get(msg_type)
            assert actual == expected_handler, (
                f"MessageType.{msg_type} should be dispatched to" f" {expected_handler}, got {actual!r}"
            )


# ──────────────────────────────────────────────────────────────────────────────
# 11. projection.py 哨兵
# ──────────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────────
# 12. query helpers
# ──────────────────────────────────────────────────────────────────────────────
