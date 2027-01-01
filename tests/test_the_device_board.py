"""给人看的设备总表:每台怎么样、手上几件事、各用着哪几台;改名、移除在这里就办完。

接入平面、设备表、连接表、「手上的事」都是真的(``core/device_onboarding/board.py`` 只是把它们拼起来)。
"""

from __future__ import annotations

import asyncio
import types

import pytest

from core.device_onboarding.board import THIS_COMPUTER, build_board
from core.device_onboarding.device_card import live_dispatches, record_dispatch, record_result
from core.device_onboarding.service import get_onboarding_service
from tests.test_agent_can_onboard_and_use_devices import _agent, _udm, env  # noqa: F401


@pytest.fixture
def hand(env, monkeypatch):  # noqa: F811
    from core import carry_on, tailnet_node

    book = carry_on.Unfinished()
    monkeypatch.setattr(carry_on, "get_unfinished", lambda: book)
    monkeypatch.setattr(
        tailnet_node, "get_tailnet_node", lambda: types.SimpleNamespace(ip="", running=False, peers=None)
    )
    return book


def _ucm():
    from core.unified.connection_manager import get_unified_connection_manager

    return get_unified_connection_manager()


def _device(device_id, name, **channels):
    _udm().register_device_from_dict(device_id, {"device_name": name, "device_type": "android"})
    for channel, on in channels.items():
        _ucm().report_presence(device_id, channel, on)


def _row(device_id):
    return next(d for d in build_board()["devices"] if d["id"] == device_id)


def test_this_computer_comes_first_and_only_once(hand):
    rows = build_board()["devices"]
    assert rows[0]["id"] == THIS_COMPUTER and rows[0]["state"] == "online"
    # 桌面运行时会把自己也登记成一台(打开跨设备时);搬家前那台电脑留下的也一样
    _udm().register_device_from_dict(
        "galaxy_desktop_old-pc", {"device_name": "Galaxy Desktop (old-pc)", "has_presence_runtime": True}
    )
    assert [d["id"] for d in build_board()["devices"]] == [THIS_COMPUTER]


def test_seen_in_the_network_is_not_the_same_as_connected(hand):
    _device("phone-1", "小米 14", tailnet=True)
    phone = _row("phone-1")
    assert (phone["state"], phone["path"], phone["away"]) == ("seen", "", True), "App 没开:看得到,派不了活"


def test_each_piece_of_work_says_which_devices_it_uses(hand):
    from core import carry_on

    _device("phone-1", "小米 14")

    job = carry_on.begin("挑十张照片发给家里", source="chat")
    step = record_dispatch("phone-1", "execute_goal", title="打开相册")
    busy = build_board()
    record_result(step, True)
    after = build_board()
    carry_on.end(job)
    [w] = busy["works"]
    assert (w["title"], w["devices"]) == ("挑十张照片发给家里", ["phone-1"])
    rows = {d["id"]: d for d in busy["devices"]}
    assert rows["phone-1"]["doing"] == ["打开相册"] and rows[THIS_COMPUTER]["doing"] == []
    rows = {d["id"]: d for d in after["devices"]}
    assert rows["phone-1"]["doing"] == [] and rows[THIS_COMPUTER]["doing"] == ["挑十张照片发给家里"]
    assert build_board()["works"] == [], "做完就不在手上了"


def test_work_stopped_at_a_question_says_it_is_waiting_for_you(hand):
    from core import carry_on
    from core.human_wait import waiting_for_human

    async def asks():
        job = carry_on.begin("给妈妈发条微信", source="chat")
        async with waiting_for_human():  # 批准、手表上问、ask_human 都走这一处
            asking = build_board()
        going = build_board()
        carry_on.end(job)
        return asking, going

    asking, going = asyncio.run(asks())
    assert asking["works"][0]["waiting"] and asking["devices"][0]["doing"] == [], "停着等人,不算在做"
    assert not going["works"][0]["waiting"] and going["devices"][0]["doing"] == ["给妈妈发条微信"]


def test_the_battery_is_told_in_percent(hand):
    from core.device_state import store

    _device("phone-1", "小米 14", bridge=True)
    store("phone-1", {"battery": 0.62})
    assert _row("phone-1")["battery"] == 62


def test_work_nobody_waits_for_and_work_already_over_is_not_shown(hand):
    from core import carry_on

    record_dispatch("phone-1", "launch_app", awaited=False)
    assert live_dispatches() == []
    job = carry_on.begin("叫停的那一件", source="chat")
    record_dispatch("phone-1", "execute_goal")  # 等结果的那一侧被中途取消,没人来销账
    carry_on.end(job)
    assert live_dispatches() == []


def test_a_given_name_survives_the_device_registering_again(hand):
    _device("phone-1", "23127PN0CC")
    assert _agent("devices__rename", {"device_id": "phone-1", "name": "我的手机"})["success"]
    _device("phone-1", "23127PN0CC")
    assert _row("phone-1")["name"] == "我的手机"
    get_onboarding_service().rename(THIS_COMPUTER, "书房")
    assert build_board()["devices"][0]["name"] == "书房"
    assert not get_onboarding_service().rename("nobody", "x")["success"]


def test_removing_from_anywhere_takes_back_the_token_and_the_connection(hand, monkeypatch):
    from core import capability_token as ct

    _device("phone-1", "小米 14")
    token = ct.issue_token("phone-1", ["chat"])
    closed = []

    async def close(device_id, **_):
        closed.append(device_id)

    monkeypatch.setattr(_ucm(), "close_device", close)
    assert asyncio.run(get_onboarding_service().remove("phone-1"))["success"]
    assert not ct.verify_token(token).valid and closed == ["phone-1"]
    assert "phone-1" not in [d["id"] for d in build_board()["devices"]]
