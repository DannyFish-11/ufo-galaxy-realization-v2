"""
Node 71 - MultiDeviceCoordination Core Module
核心模块导出

架构定位（PR-7）：Node_71 为编排/协调消费者，不充当对等的规范设备注册权威。
规范设备摄取路径：ingest_canonical_device_view() / canonical_device_view_adapter

"""
from .canonical_device_view_adapter import (
    CoordinationDeviceView,
    CoordinationDeviceStatus,
    adapt_registered_runtime_device,
    adapt_registered_runtime_device_dict,
    refresh_coordination_view,
)

__all__ = [
    # Canonical Device Intake (PR-7)
    "CoordinationDeviceView", "CoordinationDeviceStatus",
    "adapt_registered_runtime_device", "adapt_registered_runtime_device_dict",
    "refresh_coordination_view",
]
