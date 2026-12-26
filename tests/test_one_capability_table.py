"""能力只登记一份:各处看到的是同一张表,谁增删了别处马上看得见。"""

import asyncio

import pytest

from core.agent.capability_registry import CapabilityRegistry
from core.capability_bus import get_capability_bus, reset_capability_bus
from core.capability_orchestrator import CapabilityOrchestrator
from core.capability_runtime import get_capability_runtime_snapshot
from core.unified.capability_resolver import get_capability_resolver
from core.unified.device_manager import UnifiedDevice, get_unified_device_manager, reset_unified_device_manager


@pytest.fixture()
def table():
    reset_unified_device_manager()
    before = dict(CapabilityRegistry.get_instance()._items)
    reset_capability_bus()
    yield CapabilityRegistry.get_instance()
    reset_capability_bus()
    CapabilityRegistry.get_instance()._items.update(before)


def _seen_everywhere():
    listed = CapabilityOrchestrator().list_capabilities()
    return [
        sorted(i.name for i in CapabilityRegistry.get_instance().list_items()),
        sorted(e.name for e in get_capability_bus().list_all()),
        sorted(get_capability_runtime_snapshot()["capabilities"]),
        [len(listed)],
    ]


def test_every_view_lists_the_same_things(table):
    table.inject_mcp_tool("srv", "search", "find", {"type": "object"})
    table.inject_skill("weather", "weather", "天气", {"type": "object"})
    get_capability_bus().register_device_capability("phone", "tap", "点一下")
    a, b, c, n = _seen_everywhere()
    assert a == b == c == ["device__phone__tap", "mcp__srv__search", "skill__weather"] and n == [3]
    table.eject("mcp__srv__search")
    a, b, c, n = _seen_everywhere()
    assert a == b == c == ["device__phone__tap", "skill__weather"] and n == [2]


def test_what_the_model_reads_follows_at_once(table):
    """读缓存的那一层不等 60 秒过期。"""
    names = lambda: {c.name for c in get_capability_resolver().resolve_all()}  # noqa: E731
    assert names() == set()
    table.inject_skill("weather", "weather", "天气", {"type": "object"})
    assert names() == {"skill__weather"}
    table.eject("skill__weather")
    assert names() == set()


def test_switching_one_off_takes_it_from_the_model_and_a_reload_keeps_it_off(table):
    table.inject_skill("weather", "weather", "天气", {"type": "object"})
    o = CapabilityOrchestrator()
    assert o.disable_capability("skill_weather")
    assert get_capability_resolver().resolve_all() == [] and table.list_tools() == []
    assert [c["enabled"] for c in o.list_capabilities()] == [False]
    table.inject_skill("weather", "weather", "天气", {"type": "object"})
    assert table.list_tools() == []
    assert o.enable_capability("skill_weather") and len(table.list_tools()) == 1
    assert o.disable_capability("没有这个") is False


def test_a_removed_device_takes_all_its_entries_along(table):
    devices = get_unified_device_manager()
    devices.register_device(
        UnifiedDevice(
            device_id="gone1", device_name="旧手机", device_type="android", capabilities=["tap", "read_screen"]
        )
    )
    asyncio.run(table.refresh(force=True))
    assert [i.name for i in table.list_items()] == ["device__gone1__tap", "device__gone1__read_screen"]
    devices.unregister_device("gone1")
    assert [i.name for i in table.list_items() if "gone1" in i.name] == []


def _phone(**kw):
    return UnifiedDevice(device_id="p1", device_name="手机", device_type="android", **kw)


def test_what_a_device_can_do_is_one_set_for_routing_too(table):
    """此前每写一条动作就把整台设备的能力换成那一条,派活时按「相机」找不到这台手机。"""
    from core.capability_network_runtime_policy import query_routable_executors

    get_unified_device_manager().register_device(_phone(capabilities=["camera", "tap", "swipe"], status="online"))
    for need in ("camera", "tap", "swipe"):
        assert "p1" in [e.node_id for e in query_routable_executors([need])], need


def test_an_action_taken_back_on_the_phone_stays_gone(table):
    """人在手机上收回权限后,这台设备少报一个动作;下一轮对话重登记时不能又把它添回来。"""
    from galaxy_gateway.android.handlers.capability_report import _sync_supported_actions_to_capability_authority

    devices = get_unified_device_manager()
    devices.register_device(_phone(capabilities=["tap", "read_sms"]))
    _sync_supported_actions_to_capability_authority(
        device_id="p1",
        supported_actions=["tap"],
        version="1.0",
        capability_schemas=[{"action": "tap", "description": "点一下"}],
    )
    table.register_device(devices.get_device("p1"))
    asyncio.run(table.refresh(force=True))
    assert [(i.name, i.description) for i in table.device_items("p1")] == [("device__p1__tap", "点一下")]


def test_an_offline_device_offers_nothing_until_it_is_back(table):
    from core.unified.models import UnifiedDeviceStatus

    devices = get_unified_device_manager()
    devices.register_device(_phone(capabilities=["tap"], status=UnifiedDeviceStatus.ONLINE))
    assert [i.name for i in table.list_tools()] == ["device__p1__tap"]
    devices.update_device_status("p1", UnifiedDeviceStatus.OFFLINE)
    assert table.list_tools() == []
    devices.update_device_status("p1", UnifiedDeviceStatus.ONLINE)
    assert len(table.list_tools()) == 1


def test_what_the_phone_reports_later_also_reaches_routing(table):
    from core.capability_network_runtime_policy import query_routable_executors
    from core.unified.models import UnifiedDeviceStatus
    from galaxy_gateway.android.handlers.capability_report import _sync_supported_actions_to_capability_authority

    def who(need):
        return [e.node_id for e in query_routable_executors([need])]

    devices = get_unified_device_manager()
    devices.register_device(_phone(capabilities=["camera"], status=UnifiedDeviceStatus.ONLINE))
    _sync_supported_actions_to_capability_authority(
        device_id="p1", supported_actions=["tap", "message_me"], capability_schemas=[], version="1.0"
    )
    for need in ("camera", "tap", "message_me"):
        assert "p1" in who(need), need
    devices.update_device_status("p1", UnifiedDeviceStatus.OFFLINE)
    assert "p1" not in who("tap")
