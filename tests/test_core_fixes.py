"""
综合测试：验证所有核心修复

覆盖范围：
1. NLU 引擎 AI 模型集成（降级逻辑）
2. 学习系统数据库持久化
3. Agent 通信消息总线
4. 知识库持久化和搜索模式标识
5. Memory System 连接池
6. 自主编程引擎安全性
7. L4 主循环 task_history 限制
"""

import asyncio
import json
import os
import sys
import tempfile
import uuid

import pytest

# 确保项目根目录在 path 中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# =============================================================================
# 1. NLU 引擎测试
# =============================================================================


# =============================================================================
# 2. 学习系统持久化测试
# =============================================================================


# =============================================================================
# 3. Agent 消息总线测试
# =============================================================================


class TestAgentMessageBus:
    """测试 Agent 通信消息总线"""

    def _make_bus(self):
        from core.agent_factory import AgentMessageBus

        return AgentMessageBus()

    def test_register_and_send(self):
        bus = self._make_bus()
        bus.register("agent_a")
        bus.register("agent_b")

        from core.agent_factory import AgentMessage

        msg = AgentMessage(
            id="msg_001",
            sender_id="agent_a",
            receiver_id="agent_b",
            msg_type="task_assign",
            payload={"task": "test"},
        )
        result = asyncio.run(bus.send(msg))
        assert result is True

        received = asyncio.run(bus.receive("agent_b", timeout=1.0))
        assert received is not None
        assert received.id == "msg_001"
        assert received.payload["task"] == "test"

    def test_send_to_unknown_agent(self):
        bus = self._make_bus()
        from core.agent_factory import AgentMessage

        msg = AgentMessage(
            id="msg_002",
            sender_id="agent_a",
            receiver_id="nonexistent",
            msg_type="task_assign",
            payload={},
        )
        result = asyncio.run(bus.send(msg))
        assert result is False

    def test_broadcast(self):
        bus = self._make_bus()
        bus.register("sender")
        bus.register("recv_1")
        bus.register("recv_2")
        asyncio.run(bus.broadcast("sender", "status_query", {"check": True}))

        msg1 = asyncio.run(bus.receive("recv_1", timeout=1.0))
        msg2 = asyncio.run(bus.receive("recv_2", timeout=1.0))
        assert msg1 is not None
        assert msg2 is not None
        assert msg1.msg_type == "status_query"

    def test_receive_timeout(self):
        bus = self._make_bus()
        bus.register("empty_agent")
        received = asyncio.run(bus.receive("empty_agent", timeout=0.1))
        assert received is None

    def test_unregister(self):
        bus = self._make_bus()
        bus.register("agent_x")
        bus.unregister("agent_x")

        from core.agent_factory import AgentMessage

        msg = AgentMessage(
            id="msg_003",
            sender_id="other",
            receiver_id="agent_x",
            msg_type="task_assign",
            payload={},
        )
        result = asyncio.run(bus.send(msg))
        assert result is False


# =============================================================================
# 4. 知识库持久化和搜索模式标识测试
# =============================================================================


class TestKnowledgeBaseSystem:
    """测试知识库系统"""

    def _make_kb(self, tmp_dir):
        from nodes.Node_72_KnowledgeBase.knowledge_base_system import KnowledgeBaseSystem

        return KnowledgeBaseSystem(persist_directory=tmp_dir)

    def test_add_and_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = self._make_kb(tmp)
            entry_id = kb.add_knowledge("Python 是一种编程语言", {"category": "编程"})
            assert entry_id is not None

            results = kb.search("Python")
            assert len(results) >= 1
            # 搜索模式应为 vector 或 keyword（取决于向量后端是否可用）
            assert results[0].metadata.get("_search_mode") in ("keyword", "vector")

    def test_persistence_across_instances(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb1 = self._make_kb(tmp)
            kb1.add_knowledge("持久化测试数据", {"category": "test"})

            # 创建新实例，验证数据已恢复
            kb2 = self._make_kb(tmp)
            assert len(kb2.knowledge_entries) == 1

    def test_update_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = self._make_kb(tmp)
            entry_id = kb.add_knowledge("原始内容")
            assert kb.update_knowledge(entry_id, "更新后的内容")
            assert kb.knowledge_entries[entry_id].content == "更新后的内容"

            assert kb.delete_knowledge(entry_id)
            assert entry_id not in kb.knowledge_entries

    def test_statistics(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = self._make_kb(tmp)
            initial_count = kb.get_statistics()["total_entries"]
            kb.add_knowledge("内容1", {"category": "A"})
            kb.add_knowledge("内容2", {"category": "B"})
            stats = kb.get_statistics()
            # 可能包含向量后端中的已有条目
            assert stats["total_entries"] >= initial_count + 2


# =============================================================================
# 5. Memory System 测试
# =============================================================================


class TestMemoryDatabase:
    """测试记忆数据库"""

    def _make_db(self, tmp_dir):
        from nodes.Node_100_MemorySystem.main import MemoryDatabase

        db_path = os.path.join(tmp_dir, "test_memory.db")
        return MemoryDatabase(db_path)

    def test_store_and_retrieve_experience(self):
        from nodes.Node_100_MemorySystem.main import Experience

        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            exp = Experience(
                id="exp_001",
                timestamp="2026-01-01T00:00:00",
                command="test command",
                context={"key": "value"},
                actions=[{"type": "click"}],
                result={"status": "success"},
                success=True,
                duration=1.5,
                session_id="session_001",
            )
            assert db.store_experience(exp) is True

            results = db.retrieve_experiences("test", limit=10)
            assert len(results) == 1
            assert results[0].command == "test command"

    def test_store_and_get_knowledge(self):
        from nodes.Node_100_MemorySystem.main import Knowledge

        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            k = Knowledge(
                id="k_001",
                topic="test_topic",
                content="知识内容",
                source="test",
                confidence=0.9,
                created_at="2026-01-01",
                updated_at="2026-01-01",
            )
            assert db.store_knowledge(k) is True

            results = db.get_knowledge("test_topic")
            assert len(results) == 1
            assert results[0].confidence == 0.9


# =============================================================================
# 6. 自主编程引擎安全性测试
# =============================================================================


class TestAutonomousCodingEngine:
    """写代码的引擎只碰工作目录里的文件。"""

    def _make_engine(self, tmp_dir):
        from enhancements.coding.autonomous_coding_engine_v2 import AutonomousCodingEngineV2

        return AutonomousCodingEngineV2(workspace_root=tmp_dir)

    def test_a_file_inside_the_workspace_is_written(self, tmp_path):
        self._make_engine(str(tmp_path))._save_code("pkg/test_a.py", "x = 1\n")
        assert (tmp_path / "pkg" / "test_a.py").read_text() == "x = 1\n"

    @pytest.mark.parametrize("path", ["../out.py", "a/../../out.py", "/etc/galaxy_out.py"])
    def test_paths_leading_out_of_the_workspace_are_refused(self, tmp_path, path):
        engine = self._make_engine(str(tmp_path / "ws"))
        with pytest.raises(ValueError, match="工作目录"):
            engine._save_code(path, "x")
        with pytest.raises(ValueError, match="工作目录"):
            engine._read_existing_code([path])
        assert not (tmp_path / "out.py").exists()


# =============================================================================
# 7. L4 主循环测试
# =============================================================================


# =============================================================================
# 8. Android Bridge 测试
# =============================================================================


class TestAndroidBridge:
    """测试 Android 桥接服务"""

    def _make_bridge(self):
        from galaxy_gateway.android_bridge import AndroidBridge

        return AndroidBridge()

    def test_device_health_empty(self):
        bridge = self._make_bridge()
        health = bridge.get_device_health()
        assert health["total"] == 0
        assert health["healthy"] == 0

    def test_device_register(self, monkeypatch):
        # Ingress auth is secure-by-default: configure a test token so the
        # registration passes the gateway authentication boundary.
        monkeypatch.setenv("GALAXY_API_TOKEN", "test-token-device-register")
        bridge = self._make_bridge()

        class MockWebSocket:
            async def send_json(self, data):
                pass

        msg = {
            "type": "device_register",
            "device_id": "test_device_001",
            "device_type": "android_phone",
            "platform": "android",
            "model": "Pixel 7",
            "os_version": "14",
            "auth_token": "test-token-device-register",
        }
        result = asyncio.run(bridge.handle_message(MockWebSocket(), msg))
        assert result is not None
        assert result["success"] is True

        devices = bridge.get_connected_devices()
        assert len(devices) == 1
        assert devices[0].model == "Pixel 7"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
