"""从 Home Assistant 进设备列表的只有家里的设备,而且列出来的动作都真做得到。"""

import asyncio
import re

import pytest

from core import node_invocation
from core.ha_bridge import HABridge
from core.smart_home_tools import DEVICE_ACTIONS, device_actions, dispatch_home_tool
from core.unified.device_manager import get_unified_device_manager, reset_unified_device_manager
from tests.fake_home_assistant import FakeHomeAssistant


@pytest.fixture()
def ha(monkeypatch):
    fake = FakeHomeAssistant()
    monkeypatch.setenv("HOME_ASSISTANT_URL", fake.url)
    monkeypatch.setenv("HOME_ASSISTANT_TOKEN", "t")
    monkeypatch.setenv("GALAXY_AUTONOMY", "autonomous")
    reset_unified_device_manager()
    fake.devices = lambda: {d.device_id: d for d in get_unified_device_manager().list_devices()}
    yield fake
    reset_unified_device_manager()
    fake.stop()


def test_the_sun_a_zone_and_a_person_are_not_devices(ha):
    n = asyncio.run(HABridge().mirror_devices())
    names = ("light.living", "cover.curtain", "lock.door", "media_player.speaker", "sensor.temp", "scene.movie")
    assert ha.devices()["ha_scene.movie"].status.value == "online", "没启动过的场景状态是 unknown,不是离线"
    assert set(ha.devices()) == {f"ha_{e}" for e in names} and n == len(names)


def test_without_the_device_table_it_still_tells_by_kind(ha, monkeypatch):
    from core.device_onboarding import ha_client

    async def refuse(*_a, **_k):
        raise ha_client.HAUnavailable("no")

    monkeypatch.setattr(ha_client, "ha_ws_command", refuse)
    asyncio.run(HABridge().mirror_devices())
    assert "ha_sun.sun" not in ha.devices() and "ha_light.living" in ha.devices()


def test_every_action_on_the_card_reaches_home_assistant(ha, monkeypatch):
    """此前窗帘、门锁、音箱的动作列在卡上,真去调却全被拒。"""
    from core import smart_home_tools

    monkeypatch.setattr(smart_home_tools, "_LOOK_AGAIN_S", (0,))
    from core.device_onboarding.agent_tools import _invoke_home_assistant

    async def go():
        await HABridge().mirror_devices()
        out = {}
        for d in ha.devices().values():
            for action in d.capabilities:
                r = await _invoke_home_assistant(d, action, {}, "s")
                # 这个假服务器收下命令、设备不动:读回来对不上的照实说没做到,但命令都到了
                assert r["success"] or "命令收下了" in r["error"], (d.device_id, action, r)
                out[(d.device_id, action)] = r
        return out

    out = asyncio.run(go())
    sent = [p for p, _ in ha.posts]
    for service in ("cover/open_cover", "cover/close_cover", "lock/unlock", "media_player/media_play", "light/turn_on"):
        assert service in sent
    assert out[("ha_sensor.temp", "read_state")]["devices"][0]["state"] == "23"


def test_an_action_the_device_does_not_have_is_refused_with_what_it_can_do(ha):
    r = asyncio.run(dispatch_home_tool("control", {"device": "lock.door", "action": "set_temperature"}))
    assert not r["success"] and "unlock" in r["error"] and ha.posts == []
    r = asyncio.run(dispatch_home_tool("control", {"device": "sensor.temp", "action": "on"}))
    assert not r["success"] and ha.posts == []


def test_the_list_is_devices_and_a_search_finds_the_rest(ha):
    listed = asyncio.run(dispatch_home_tool("devices", {}))["devices"]
    assert "sun.sun" not in [d["entity_id"] for d in listed] and "lock.door" in [d["entity_id"] for d in listed]
    found = asyncio.run(dispatch_home_tool("devices", {"query": "sun"}))["devices"]
    assert "sun.sun" in [d["entity_id"] for d in found]


def test_the_person_is_asked_with_the_name_they_know(ha, monkeypatch):
    from core import smart_home_tools

    said = []

    async def ask(action, params, what):
        said.append(what)
        return {"success": True}

    monkeypatch.setattr(smart_home_tools, "_invoke_asking", ask)
    asyncio.run(HABridge().mirror_devices())
    asyncio.run(dispatch_home_tool("control", {"device": "lock.door", "action": "unlock"}))
    assert said == ["开锁 大门"]


def test_the_parameters_go_through(ha):
    args = {"device": "cover.curtain", "action": "set_cover_position", "params": {"position": 40}}
    assert asyncio.run(dispatch_home_tool("control", args))["success"]
    assert ha.posts == [("cover/set_cover_position", {"entity_id": "cover.curtain", "position": 40})]


def test_a_made_up_action_cannot_change_the_address(ha):
    params = {"device_id": "light.living", "action": "../../config", "params": {}}
    asyncio.run(node_invocation.invoke_node("Node_27_SmartHome", "control", params))
    assert ha.posts == []


def test_names_are_home_assistant_service_names():
    assert all(re.fullmatch(r"[a-z_]+", a) for acts in DEVICE_ACTIONS.values() for a in acts)
    assert device_actions("sun.sun") == [] and device_actions("camera.door") == ["read_state"]
