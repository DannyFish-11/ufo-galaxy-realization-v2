"""
系统完整性测试 — 验证所有修复都已生效
"""

import os
import sys

import pytest

# Ensure project root is on the path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ── Phase 1: Import crash protection ────────────────────


class TestPhase1ImportProtection:
    """All L4 modules should be importable without crashing."""

    def test_placeholder_api_keys_not_loaded(self):
        from core.unified_config import UnifiedConfig

        assert UnifiedConfig._is_placeholder("sk-YOUR_OPENAI_KEY_HERE") is True
        assert UnifiedConfig._is_placeholder("sk-real-key-abc123") is False
        assert UnifiedConfig._is_placeholder(42) is False


# ── Phase 2: Device subsystem fixes ────────────────────


class TestPhase2DeviceSubsystem:
    """Device subsystem fixes are in place."""

    def test_windows_agent_acts_through_the_one_desktop_chain(self):
        """Windows 设备 Agent 不再自己调 pyautogui(那是坐标级的第二份):动手交给桌面自动化整体(仲裁器),
        而且只对这台电脑动手。"""
        import inspect

        from core.device_agent_manager import WindowsDeviceAgent

        source = inspect.getsource(WindowsDeviceAgent.execute_command)
        assert "get_windows_arbiter" in source and "structural_only=True" in source
        assert "import pyautogui" not in inspect.getsource(WindowsDeviceAgent)
        assert "_is_this_machine" in source

    def test_node08_fetch_uses_httpx_client(self):
        # Node_08_Fetch 从 aiohttp mock 改成了 httpx 异步客户端。
        #
        # 客户端的**构造方式**后来又变过一次:出站请求现在走
        # nodes.common.url_guard.guarded_async_client(),它内部返回的仍是
        # httpx.AsyncClient,只是额外挂了一个 SSRF 守卫钩子(每一跳重定向都过)。
        # 这条用例的本意是"这个节点用的是 httpx 异步客户端",那一点没变 ——
        # 变的只是不再直接写 httpx.AsyncClient(。断言相应放宽到"两种写法之一",
        # 而不是继续钉死已经不该再出现的那一种。
        source_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "nodes",
            "Node_08_Fetch",
            "main.py",
        )
        with open(source_path) as f:
            content = f.read()
        assert "httpx" in content
        assert (
            "guarded_async_client" in content or "httpx.AsyncClient" in content
        ), "Node_08_Fetch 既没走守卫工厂也没直接用 httpx.AsyncClient —— 出站客户端换成什么了?"

    def test_device_router_uses_asyncio_event(self):
        pytest.importorskip(
            "fastapi",
            reason="galaxy_gateway.device_router requires fastapi — skip when not installed",
        )
        import inspect

        from galaxy_gateway.device_router import DeviceRouter

        source = inspect.getsource(DeviceRouter.dispatch_task)
        assert "asyncio.Event" in source or "asyncio.wait_for" in source
        assert "for _ in range(30)" not in source


# ── Phase 3: Agent execution + skills ────────────────────


class TestPhase3AgentSkills:
    """Agent factory reports simulated status; skills have handlers."""

    def test_skill_loader_available(self):
        from core.skill_loader import skill_loader

        # skill_loader 单例应可实例化且有 list_skills 方法
        skills = skill_loader.list_skills()
        assert isinstance(skills, list), "list_skills() should return a list"


# ── Phase 4: Cross-device coordination ────────────────────


class TestPhase4CrossDevice:
    """Private method renamed; hardcoded URL replaced."""

    def test_dispatch_task_is_public(self):
        pytest.importorskip(
            "fastapi",
            reason="galaxy_gateway.device_router requires fastapi — skip when not installed",
        )
        from galaxy_gateway.device_router import DeviceRouter

        assert hasattr(DeviceRouter, "dispatch_task")
        assert not hasattr(DeviceRouter, "_dispatch_single_device_task")

    def test_cross_device_coordinator_uses_public_method(self):
        source_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "galaxy_gateway",
            "cross_device_coordinator.py",
        )
        with open(source_path) as f:
            content = f.read()
        assert "_dispatch_single_device_task" not in content

    def test_node71_goes_through_the_one_device_control_service(self):
        source_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "nodes",
            "Node_71_MultiDeviceCoordination",
            "main.py",
        )
        with open(source_path) as f:
            content = f.read()
        assert "device_control.execute_action(" in content


# ── Phase 5: Reasoning + learning fakes ────────────────────


class TestPhase5ReasoningLearning:
    """Goal decomposer uses LLM path; experiment is real; confidence normalized."""

    def test_confidence_formula_normalized(self):
        source_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "core",
            "ai_intent.py",
        )
        with open(source_path) as f:
            content = f.read()
        assert "min(0.3 + best_score * 0.2, 0.9)" not in content


# ── Phase 6: Security + configurability ────────────────────


class TestPhase6SecurityConfig:
    """STUN ID random; safety thresholds configurable; digital twin logs."""

    def test_digital_twin_logs_warning(self):
        import inspect

        from core.digital_twin_engine import DigitalTwin

        source = inspect.getsource(DigitalTwin._sync_from_physical)
        assert "logger.warning" in source

    def test_llm_router_weighted_classification(self):
        source_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "core",
            "multi_llm_router.py",
        )
        with open(source_path) as f:
            content = f.read()
        assert "weighted_patterns" in content


# ── Phase 7: Architecture improvements ────────────────────


class TestPhase7Architecture:
    """Result aggregation; A/B experiment dataclass."""

    def test_aggregate_results(self):
        pytest.importorskip(
            "fastapi",
            reason="galaxy_gateway.device_router requires fastapi — skip when not installed",
        )
        from galaxy_gateway.device_router import DeviceRouter

        results = [
            {"success": True, "device_id": "dev1"},
            {"success": False, "device_id": "dev2", "error": "timeout"},
            {"success": True, "device_id": "dev3"},
        ]
        agg = DeviceRouter.aggregate_results(results)
        assert agg["total"] == 3
        assert agg["success_count"] == 2
        assert agg["failure_count"] == 1
        assert not agg["overall_success"]
        assert "dev1" in agg["results_by_device"]
