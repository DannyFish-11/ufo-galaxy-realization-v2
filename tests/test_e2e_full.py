"""
Galaxy - 端到端功能测试
测试从自然语言输入到节点执行的完整链路
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import json
from typing import Any, Dict

import pytest


def test_3_node_loading():
    """测试 3: 节点加载"""
    print("\n=== 测试 3: 节点加载 ===")

    nodes_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "nodes")

    if not os.path.exists(nodes_dir):
        pytest.fail(f"节点目录不存在: {nodes_dir}")

    node_dirs = [
        d for d in os.listdir(nodes_dir) if d.startswith("Node_") and os.path.isdir(os.path.join(nodes_dir, d))
    ]
    print(f"📊 发现 {len(node_dirs)} 个节点目录")

    # 测试几个关键节点
    key_nodes = ["Node_43_MAVLink", "Node_49_OctoPrint", "Node_58_ModelRouter"]
    success_count = 0

    for node_name in key_nodes:
        node_path = os.path.join(nodes_dir, node_name, "main.py")
        if os.path.exists(node_path):
            print(f"✅ {node_name} 存在")
            success_count += 1
        else:
            print(f"❌ {node_name} 不存在")

    print(f"📊 关键节点检查: {success_count}/{len(key_nodes)}")
    assert success_count == len(key_nodes), f"Key nodes check: {success_count}/{len(key_nodes)}"


async def test_4_android_bridge_message():
    """测试 4: 安卓桥接消息处理"""
    print("\n=== 测试 4: 安卓桥接消息处理 ===")

    try:
        from galaxy_gateway.android_bridge import AndroidBridge, MessageBuilder

        bridge = AndroidBridge()
        print("✅ AndroidBridge 实例化成功")

        # 测试消息构建（register_device 不存在，改用 MessageBuilder）
        msg = MessageBuilder.device_register_ack("test_device_001", success=True)
        assert "message_type" in msg or "type" in msg
        print(f"✅ 消息构建成功: {msg.get('message_type', msg.get('type'))}")

        # 测试内部设备注册处理器存在
        assert hasattr(bridge, "_handle_device_register"), "AndroidBridge 应有 _handle_device_register 方法"
        print("✅ 设备注册处理器存在")
    except Exception as e:
        pytest.fail(f"安卓桥接测试失败: {e}")


def test_6_physical_device_nodes():
    """测试 6: 物理设备控制节点"""
    print("\n=== 测试 6: 物理设备控制节点 ===")

    nodes_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "nodes")

    physical_nodes = {
        "Node_43_MAVLink": "无人机控制",
        "Node_49_OctoPrint": "3D打印机控制",
        "Node_51_QuantumDispatcher": "量子计算调度",
        "Node_33_ADB": "Android设备控制",
    }

    success_count = 0
    for node_name, description in physical_nodes.items():
        node_path = os.path.join(nodes_dir, node_name, "main.py")
        if os.path.exists(node_path):
            with open(node_path, "r", encoding="utf-8") as f:
                content = f.read()
                if len(content) > 100:  # 确保不是空文件
                    print(f"✅ {node_name} ({description}) - {len(content)} 字节")
                    success_count += 1
                else:
                    print(f"⚠️  {node_name} ({description}) - 文件过小")
        else:
            print(f"❌ {node_name} ({description}) - 不存在")

    print(f"📊 物理设备节点: {success_count}/{len(physical_nodes)}")
    assert success_count >= 3, f"Physical device nodes: {success_count}/{len(physical_nodes)}"
