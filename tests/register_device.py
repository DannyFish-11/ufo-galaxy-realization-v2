"""测试共用:照真实登记那条路登记一台设备,返回它进能力表的动作数。"""

import pytest

from core.agent.capability_registry import CapabilityRegistry
from core.unified.device_manager import (
    get_unified_device_manager,
    reset_unified_device_manager,
)


def register_device(info: dict) -> int:
    get_unified_device_manager().register_device_from_dict(info["device_id"], info)
    return len(CapabilityRegistry.get_instance().device_items(info["device_id"]))


@pytest.fixture(autouse=True)
def leave_no_devices():
    """用它的测试文件跑完一条就清名册,别的测试不该看见这些设备。"""
    yield
    reset_unified_device_manager()
