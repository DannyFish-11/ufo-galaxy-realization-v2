"""剪贴板从一台设备到另一台:电脑这边是真的剪贴板,手机这边按它自己的帧在真实入口上应答。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys

import pytest

from core.device_onboarding.agent_tools import dispatch_devices_tool
from tests.test_watch_reaches_the_central_agent import (  # noqa: F401 — 夹具与真实入口共用一份
    _connect,
    _eventually,
    _online,
    _recv,
    _register,
    _report,
    _watch_capability_report_frame,
    _watch_command_result_frame,
    gateway,
    watch_id,
)

COPIED = "  验证码 8848\nhttps://example.com/?a=1&b='2'\n"


@pytest.fixture
def computer(monkeypatch, tmp_path):
    """这台电脑,带一块能用的真剪贴板。"""
    from device_client.executors import select_executor

    if sys.platform.startswith("win"):
        yield select_executor()
        return
    if not all(map(shutil.which, ("Xvfb", "xdotool", "xclip"))):
        pytest.skip("这台机器没有 Xvfb / xdotool / xclip")
    display = f":{80 + os.getpid() % 9}"
    x = subprocess.Popen(["Xvfb", display], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (tmp_path / "xauth").touch()
    monkeypatch.setenv("DISPLAY", display)
    monkeypatch.setenv("XAUTHORITY", str(tmp_path / "xauth"))
    try:
        assert _eventually(lambda: subprocess.run(["xdotool", "getmouselocation"], capture_output=True).returncode == 0)
        yield select_executor()
    finally:
        x.terminate()
        x.wait(timeout=5)


def _phone(ws, phone_id):
    """能读能写剪贴板的手机,按 PhoneCenterHost 报的那两个动作。"""
    _register(ws, phone_id)
    assert _eventually(lambda: _online(phone_id))
    frame = _watch_capability_report_frame(phone_id)
    text = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    frame["supported_actions"] = ["get_clipboard", "set_clipboard"]
    frame["self_description"]["actions"] = [
        {"name": "get_clipboard", "description": "Read", "effect": "read", "params": {"type": "object"}},
        {"name": "set_clipboard", "description": "Put", "effect": "act", "params": text},
    ]
    _report(ws, frame)


def _copy(gateway, source, target):  # noqa: F811
    async def go():
        return await dispatch_devices_tool("clipboard", {"from": source, "to": target}, session_id="s-clip")

    return gateway.portal.start_task_soon(go)


def test_what_i_copied_on_the_computer_is_on_the_phone_and_back(gateway, watch_id, computer, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GALAXY_AUTONOMY", "autonomous")
    assert computer.execute("set_clipboard", {"text": COPIED})["success"]
    with _connect(gateway, watch_id) as ws:
        _phone(ws, watch_id)
        pending = _copy(gateway, "computer", watch_id)
        asked = _recv(ws, timeout=10.0)
        assert asked["command"] == "set_clipboard" and asked["params"]["text"] == COPIED, asked
        ws.send_json(_watch_command_result_frame(watch_id, asked["command_id"], True, {"copied": True}))
        out = pending.result(timeout=15)
        assert out == {"success": True, "from": "computer", "to": watch_id, "characters": len(COPIED)}, out

        pending = _copy(gateway, watch_id, "computer")
        asked = _recv(ws, timeout=10.0)
        assert asked["command"] == "get_clipboard", asked
        ws.send_json(_watch_command_result_frame(watch_id, asked["command_id"], True, {"text": "手机上的字"}))
        out = pending.result(timeout=15)
        assert out["success"] and "手机上的字" not in json.dumps(out, ensure_ascii=False), out
    assert computer.execute("get_clipboard")["text"] == "手机上的字"


def test_a_phone_that_will_not_say_leaves_the_computer_alone(gateway, watch_id, computer):  # noqa: F811
    assert computer.execute("set_clipboard", {"text": "原来的"})["success"]
    with _connect(gateway, watch_id) as ws:
        _phone(ws, watch_id)
        pending = _copy(gateway, watch_id, "computer")
        asked = _recv(ws, timeout=10.0)
        why = "Android did not let Mika read it."
        ws.send_json(_watch_command_result_frame(watch_id, asked["command_id"], False, {}, error=why))
        out = pending.result(timeout=15)
    assert out["success"] is False and "did not let" in out["error"], out
    assert computer.execute("get_clipboard")["text"] == "原来的"


def test_the_sentence_route_uses_the_same_copy(monkeypatch):
    """「把手机上的文本复制到电脑」那条老路和智能体的工具是同一个实现。"""
    from types import SimpleNamespace

    from core import device_orchestrator
    from core.device_types import DeviceType
    from galaxy_gateway.cross_device_coordinator import CrossDeviceCoordinator

    seen = []

    class Orchestrator:
        async def sync_clipboard(self, source, target, *, session_id=""):
            seen.append((source, target, session_id))
            return {"success": True}

    coordinator = CrossDeviceCoordinator()
    here = {DeviceType.ANDROID: [SimpleNamespace(device_id="phone-1")]}
    monkeypatch.setattr(coordinator, "_get_canonical_devices_by_type", lambda kind: here.get(kind, []))
    monkeypatch.setattr(device_orchestrator, "get_device_orchestrator", Orchestrator)
    assert asyncio.run(coordinator._sync_clipboard("把手机上的文本复制到电脑", {"session_id": "s"}))["success"]
    assert seen == [("phone-1", device_orchestrator.THIS_COMPUTER, "s")]


def test_the_model_can_find_it_when_he_asks_in_chinese():
    from core.agent.toolbox import Toolbox
    from core.device_onboarding.agent_tools import DEVICES_BUILTIN_TOOLS

    box = Toolbox(list(DEVICES_BUILTIN_TOOLS))
    assert "剪贴板" in json.dumps(box.tools, ensure_ascii=False), "没列出来的有什么,得提一句"
    found = box.find("把电脑的剪贴板放到手机")["result"]["tools"]
    assert "devices__clipboard" in [t["name"] for t in found]


def test_asking_him_does_not_write_out_what_is_on_it(monkeypatch):
    """第一次往别的设备上放要先问;问的那句里不出现剪贴板里的字(可能是密码)。"""
    from core import device_orchestrator
    from core.device_boundaries import describe

    what = describe("phone", "set_clipboard", {"text": COPIED})
    assert "8848" not in what and str(len(COPIED)) in what
    ask = {"success": False, "needs_confirmation": True, "ask_user": f"要{what}吗?"}

    async def on_device(device_id, action, params, session_id=""):
        return {"success": True, "result": {"text": COPIED}} if action == "get_clipboard" else ask

    monkeypatch.setattr(device_orchestrator, "_on_device", on_device)
    monkeypatch.setattr(device_orchestrator, "_clipboard_text", lambda got: got["result"]["text"])
    orchestrator = device_orchestrator.DeviceOrchestrator.__new__(device_orchestrator.DeviceOrchestrator)
    assert asyncio.run(orchestrator.sync_clipboard("computer", "phone")) == ask
