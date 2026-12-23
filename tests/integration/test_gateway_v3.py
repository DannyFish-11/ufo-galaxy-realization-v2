# ---------------------------------------------------------------------------
# CANONICAL LOCATION: tests/integration/test_gateway_v3.py
# Relocated from galaxy_gateway/test_gateway_v3.py
#
# NOTE: This is a manual end-to-end integration test that requires a live
# Galaxy Gateway server.  It is marked ``manual`` so that it is skipped in
# standard CI runs.  Run explicitly with:
#   pytest tests/integration/test_gateway_v3.py -m manual
# ---------------------------------------------------------------------------
"""
Galaxy Gateway v3.0 - 综合测试脚本

测试内容：
1. AIP v2.0 协议
2. 多模态传输
3. P2P 通信
4. 断点续传
5. 完整的端到端流程

作者：Manus AI
日期：2026-01-22
版本：1.0
"""

import asyncio
import json
import time
from pathlib import Path

import pytest

# 导入测试模块
try:
    from galaxy_gateway.protocol.aip_v3 import AIPMessage, MessageType, parse_message, validate_message
except ImportError as _e:
    pytest.skip(f"galaxy_gateway live-service modules not available: {_e}", allow_module_level=True)

# ============================================================================
# 测试结果
# ============================================================================


class TestResults:
    """测试结果"""

    __test__ = False  # 结果收集器,不是测试类

    def __init__(self):
        self.total = 0
        self.passed = 0
        self.failed = 0
        self.errors = []

    def add_result(self, test_name: str, passed: bool, error: str = None):
        """添加测试结果"""
        self.total += 1
        if passed:
            self.passed += 1
            print(f"✅ {test_name}")
        else:
            self.failed += 1
            print(f"❌ {test_name}")
            if error:
                print(f"   错误: {error}")
                self.errors.append(f"{test_name}: {error}")

    def print_summary(self):
        """打印汇总"""
        print("\n" + "=" * 80)
        print("测试汇总")
        print("=" * 80)
        print(f"总测试数: {self.total}")
        print(f"通过: {self.passed}")
        print(f"失败: {self.failed}")
        print(f"成功率: {self.passed/self.total*100:.1f}%")

        if self.errors:
            print("\n错误列表:")
            for error in self.errors:
                print(f"  - {error}")


# ============================================================================
# 测试函数
# ============================================================================


@pytest.fixture()
def results():
    """给每个测试一个结果收集器;收尾断言全部子检查通过。

    这些函数原是手工集成脚本(python tests/integration/test_gateway_v3.py),
    子检查失败只记录在 TestResults 里——在 pytest 下必须把它变成真实断言,
    否则永远显示通过。
    """
    r = TestResults()
    yield r
    assert r.failed == 0, f"子检查失败: {r.errors}"


async def test_aip_protocol(results: TestResults):
    """测试 AIP v3.0 协议"""
    print("\n" + "=" * 80)
    print("测试 AIP v3.0 协议")
    print("=" * 80)

    # 测试 1: 创建控制消息
    try:
        msg = AIPMessage(
            type=MessageType.COMMAND,
            device_id="phone_a",
            payload={"command": "open_app", "params": {"app": "chrome"}},
        )

        assert msg.message_id is not None
        assert msg.device_id == "phone_a"
        assert msg.type == MessageType.COMMAND

        results.add_result("AIP: 创建控制消息", True)
    except Exception as e:
        results.add_result("AIP: 创建控制消息", False, str(e))

    # 测试 2: 消息序列化与反序列化
    try:
        import json

        serialized = msg.model_dump_json()
        decoded = parse_message(json.loads(serialized))

        assert decoded.message_id == msg.message_id
        assert decoded.device_id == msg.device_id

        results.add_result("AIP: 消息序列化与反序列化", True)
    except Exception as e:
        results.add_result("AIP: 消息序列化与反序列化", False, str(e))

    # 测试 3: 消息验证
    try:
        ok, error = validate_message(msg)
        assert ok

        results.add_result("AIP: 消息验证", True)
    except Exception as e:
        results.add_result("AIP: 消息验证", False, str(e))


# ============================================================================
# 主测试函数
# ============================================================================


# ============================================================================
# 主函数
# ============================================================================


# ---------------------------------------------------------------------------
# Pytest-compatible wrapper (skipped in standard CI; run with -m manual)
# ---------------------------------------------------------------------------
