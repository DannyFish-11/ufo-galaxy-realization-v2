"""桌面自动化是**一个整体**,并且按现场挑方式(所有者定)。

System API、UIA、GUI 坐标都是桌面自动化:一张登记表(``core.desktop_automation``)、一个执行入口
(Windows 执行仲裁器)、交给 Computer Use。顺序由三样确定的事实定:这一步带了什么信息、前台程序上各后端的战绩、
现场前台是谁。只换顺序,不去兜底;每一步的结果里写明为什么这么试、谁做成的、之前谁没成。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from core import desktop_automation as da

REPO = Path(__file__).resolve().parent.parent


def _runner(name: str, calls: List[str], ok: bool = True, unsupported: bool = False):
    async def run(action: str, params: Dict[str, Any], device_id: str) -> Dict[str, Any]:
        calls.append(name)
        if unsupported:
            return {"success": False, "unsupported": True, "error": f"{name} 不接"}
        return {"success": ok, "error": "" if ok else f"{name} 没做成"}

    return run


@pytest.fixture()
def record(tmp_path):
    rec = da.TrackRecord(path=str(tmp_path / "rec.json"))
    da.reset_track_record(rec)
    yield rec
    da.reset_track_record(None)


@pytest.fixture(autouse=True)
def _no_foreground(monkeypatch):
    monkeypatch.setattr(da, "foreground_app", lambda **kw: "notepad.exe")


# ── 1. 这一步带了什么:明知做不成的不去空试 ─────────────────────────────


def test_what_the_step_carries_decides_who_is_even_asked():
    assert da.backend_can("win32", "launch_app", {}) is None
    assert da.backend_can("win32", "click", {"x": 1, "y": 2})
    assert da.backend_can("windows_uia", "find_and_click", {"name": "确定"}) is None
    assert da.backend_can("windows_uia", "find_and_click", {}), "没给名字 / automation_id 就不派给控件级"
    assert da.backend_can("pyautogui", "click", {}), "没给坐标别点 (0,0)"
    assert da.backend_can("desktop_node", "cursor_position", {}) is None


def test_a_level_nobody_can_take_is_skipped_with_the_reason(record):
    calls: List[str] = []
    uia = da.LevelRunner(da.LEVEL_UIA, [("windows_uia", _runner("windows_uia", calls))], record)
    gui = da.LevelRunner(da.LEVEL_GUI, [("pyautogui", _runner("pyautogui", calls))], record)
    order, skipped = da.arrange_levels(
        ["system_api", "uia", "gui", "vlm"],
        {"system_api": None, "uia": uia, "gui": gui, "vlm": object()},
        "click",
        {"x": 5, "y": 6},
        app="notepad.exe",
    )
    assert order == ["system_api", "uia", "gui", "vlm"], "别人注入 / 没有的执行器不替它判断;能接的保持精度顺序"
    order, skipped = da.arrange_levels(
        ["uia", "gui", "vlm"], {"uia": uia, "gui": gui, "vlm": object()}, "find_and_click", {}, app=""
    )
    assert order == ["vlm"], "没给控件名字的找控件,控件级、坐标级都接不了,只剩视觉"
    reasons = {sk["level"]: sk["why"] for sk in skipped}
    assert "名字" in reasons["uia"] and "不管这个动作" in reasons["gui"]


# ── 2. 前台程序上的战绩:一直失败的往后排 ──────────────────────────────


def test_a_backend_that_keeps_failing_on_this_app_moves_back(record):
    for _ in range(3):
        record.record("notepad.exe", "windows_uia", False, 40)
    record.record("notepad.exe", "other_uia", True, 30)
    calls: List[str] = []
    level = da.LevelRunner(
        da.LEVEL_UIA,
        [("windows_uia", _runner("windows_uia", calls)), ("other_uia", _runner("other_uia", calls))],
        record,
    )
    out = asyncio.run(level("find_and_click", {"name": "确定"}, "local"))
    assert calls == ["other_uia"], "在这个程序上一直失败的本仓 UIA 应排到另一个后面"
    assert out["backend"] == "other_uia" and out["selection"]["order"] == ["other_uia", "windows_uia"]
    assert out["selection"]["app"] == "notepad.exe"


def test_a_whole_level_that_fails_on_this_app_moves_behind_the_others_but_vision_stays_last(record):
    for _ in range(4):
        record.record("game.exe", "windows_uia", False, 10)
    uia = da.LevelRunner(da.LEVEL_UIA, [("windows_uia", _runner("windows_uia", []))], record)
    gui = da.LevelRunner(da.LEVEL_GUI, [("pyautogui", _runner("pyautogui", []))], record)
    order, _ = da.arrange_levels(
        ["uia", "gui", "vlm"], {"uia": uia, "gui": gui, "vlm": object()}, "click", {"x": 1, "y": 1}, app="game.exe"
    )
    assert order == ["gui", "uia", "vlm"], "只换顺序不去兜底:控件级挪后,仍在;视觉永远最后"


def test_no_record_means_the_default_precision_order(record):
    calls: List[str] = []
    level = da.LevelRunner(
        da.LEVEL_GUI,
        [("pyautogui", _runner("pyautogui", calls, ok=False)), ("desktop_node", _runner("desktop_node", calls))],
        record,
    )
    out = asyncio.run(level("click", {"x": 1, "y": 1}, "local"))
    assert calls == ["pyautogui", "desktop_node"]
    assert out["backend"] == "desktop_node" and out["tried"][0]["backend"] == "pyautogui"


def test_saying_it_does_not_take_the_step_is_not_counted_as_failing(record):
    level = da.LevelRunner(da.LEVEL_UIA, [("windows_uia", _runner("windows_uia", [], unsupported=True))], record)
    asyncio.run(level("find_and_click", {"name": "x"}, "local"))
    assert record.stats("notepad.exe", "windows_uia") == (0, 0, 0.0)


def test_the_record_lives_in_the_data_dir_and_comes_back(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    rec = da.TrackRecord()
    rec.record("excel.exe", "other_uia", True, 120)
    saved = json.loads((tmp_path / "desktop_backend_record.json").read_text(encoding="utf-8"))
    assert saved["excel.exe"]["backends"]["other_uia"]["ok"] == 1
    again = da.TrackRecord()
    assert again.stats("excel.exe", "other_uia")[0] == 1


# ── 4. 一个入口:仲裁器、旧入口都经它 ─────────────────────────────────


def test_the_arbiter_skips_a_level_with_the_reason_and_structural_only_never_starts_vision(record):
    from core.windows_execution_arbiter import WindowsExecutionArbiter, WinExecStatus

    vlm_calls: List[str] = []

    async def _vlm(device_id, instruction, shot):
        vlm_calls.append(instruction)
        return {"success": True}

    gui_calls: List[str] = []
    arb = WindowsExecutionArbiter(
        uia_executor=da.LevelRunner(da.LEVEL_UIA, [("windows_uia", _runner("windows_uia", []))], record),
        gui_executor=da.LevelRunner(da.LEVEL_GUI, [("pyautogui", _runner("pyautogui", gui_calls, ok=False))], record),
        vlm_executor=_vlm,
        use_defaults=False,
    )
    res = asyncio.run(arb.execute(action="find_and_click", params={}, device_id="local", structural_only=True))
    assert res.success is False and vlm_calls == [], "structural_only 不起视觉闭环"
    skipped = [a for a in res.attempts if a["status"] == WinExecStatus.SKIPPED.value and a["level"] == "uia"]
    assert skipped and "名字" in skipped[0]["error"]


def test_the_windows_agent_only_acts_on_this_machine(monkeypatch):
    from core.device_agent_manager import DeviceInfo, DeviceType, WindowsDeviceAgent

    hits: List[str] = []

    class _Arb:
        async def execute(self, **kw):
            hits.append(kw["action"])
            assert kw["structural_only"] is True

            class _R:
                success = True
                result = {"backend": "pyautogui"}

                class final_level:
                    value = "gui"

            return _R()

    monkeypatch.setattr("core.windows_execution_arbiter.get_windows_arbiter", lambda: _Arb())
    far = WindowsDeviceAgent(
        DeviceInfo(device_id="office-pc", device_type=DeviceType.WINDOWS, device_name="办公室电脑")
    )
    asyncio.run(far.connect())
    out = asyncio.run(far.execute_command("click", {"x": 1, "y": 1}))
    assert out["success"] is False and "不是本机" in out["error"] and hits == []

    here = WindowsDeviceAgent(
        DeviceInfo(device_id="pc", device_type=DeviceType.WINDOWS, device_name="这台", metadata={"host": "localhost"})
    )
    asyncio.run(here.connect())
    out = asyncio.run(here.execute_command("click", {"x": 1, "y": 1}))
    assert out == {"success": True, "method": "gui/pyautogui"} and hits == ["click"]


def test_the_status_says_what_each_level_has_here(auth_headers):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.routes import computer_use

    app = FastAPI()
    app.include_router(computer_use.router)
    body = TestClient(app).get("/api/v1/computer-use/status", headers=auth_headers).json()
    levels = {lv["level"]: lv for lv in body["desktop"]["levels"]}
    assert list(levels) == ["system_api", "uia", "gui", "vlm"]
    (uia,) = levels["uia"]["backends"]
    assert uia["name"] == "windows_uia" and (uia["available"] or uia["reason"]), "用不了要说为什么"
    assert [b["name"] for b in levels["gui"]["backends"]] == ["pyautogui", "desktop_node", "timed_hands"]


def test_the_node_path_says_not_here_for_a_device_it_does_not_know(monkeypatch):
    """坐标级那条 HTTP 打桌面自动化节点(Node_45)的路只认设备控制服务里登记过的设备:没登记就照实说「不接」,
    不记成它的失败(原先它标着「本进程键鼠」、看着随时可用,真点下去才回 Device not found 并被记一笔)。"""
    from core.device_control_service import device_control

    monkeypatch.setattr(device_control, "devices", {})
    runner, why = da._make_pyautogui()
    assert runner is not None and why == ""
    out = asyncio.run(runner("click", {"x": 1, "y": 2}, "local"))
    assert out["success"] is False and out["unsupported"] is True and "没有登记" in out["error"]


def _fake(name, level, ok):
    async def run(action, params, device_id):
        return {"success": True}

    return da.Backend(name, level, name, lambda: (run, "") if ok else (None, f"{name} 用不了"))


def test_the_banner_says_ready_only_when_this_desktop_can_be_operated():
    """启动横幅那一行说的是「这台电脑的桌面能不能动手」。只剩经桌面自动化节点给登记过的设备动手的那条路时,
    不算这台能动手:不是 Windows 桌面就照实说不适用(不算降级),是 Windows 却一条路都没有才算部分可用。"""
    remote_only = (_fake("win32", da.LEVEL_SYSTEM_API, False), _fake("pyautogui", da.LEVEL_GUI, True))
    state, line = da.summary_line(backends=remote_only, platform="linux")
    assert state == da.SUMMARY_NO_DESKTOP and "不是 Windows 桌面" in line
    state, _ = da.summary_line(backends=remote_only, platform="win32")
    assert state == da.SUMMARY_NONE
    here = (_fake("win32", da.LEVEL_SYSTEM_API, True), _fake("pyautogui", da.LEVEL_GUI, True))
    state, line = da.summary_line(backends=here, platform="linux")
    assert state == da.SUMMARY_READY and line.startswith("系统接口:win32")


def test_the_windows_only_desktop_node_says_so_off_windows(monkeypatch):
    monkeypatch.setattr(da.sys, "platform", "linux")
    runner, why = da._make_desktop_node()
    assert runner is None and "只在 Windows 上" in why


def test_the_core_services_banner_does_not_count_not_applicable_as_degraded():
    from launcher.core_services import CoreServiceLauncher

    summary, status, details = CoreServiceLauncher.banner(
        {"device_agent_manager": "running", "device_status_api": "running", "desktop_automation": "info"}
    )
    assert (summary, status) == ("设备管理、设备状态 API :8766", "ok")
    assert details[-1] == ("桌面自动化", "不适用(这台没有 Windows 桌面)", "info")
    summary, status, _ = CoreServiceLauncher.banner(
        {"device_agent_manager": "running", "device_status_api": "running", "desktop_automation": "partial"}
    )
    assert (summary, status) == ("2/3 就绪 · 桌面自动化部分可用(partial)", "warn")


def test_the_node_row_says_it_depends_on_the_device(tmp_path, monkeypatch):
    """第 6 轮真跑：状态接口把那条（名字叫 pyautogui）写成「能用」、原因空着，而启动日志同时说「pyautogui 没装」。

    这条路是 HTTP 打设备那头的桌面自动化节点，本机装没装 pyautogui 与它无关；能不能动手看那台设备登记了没有 —— 照这个说。
    """
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    rows = {r["name"]: r for lv in da.describe(app="notepad.exe")["levels"] for r in lv["backends"]}
    row = rows["pyautogui"]
    if row["available"]:
        assert "按设备" in row["reason"] and "Node_45" in row["reason"], row


def test_reading_the_controls_stays_on_one_thread(monkeypatch):
    """COM 对象跨线程用会把进程带崩:问几次、从哪条线程问、动手,都是同一条线程,而且只建一套。"""
    import sys as real_sys
    import threading
    import types

    seen = []

    class Manager:
        def __init__(self):
            seen.append(("建", threading.get_ident()))

        def execute_action(self, action):
            seen.append(("动", threading.get_ident()))
            return {"success": True}

    monkeypatch.setattr(da.sys, "platform", "win32")
    monkeypatch.setattr(da, "_uia_manager", None)
    monkeypatch.setitem(real_sys.modules, "comtypes", types.SimpleNamespace(CoInitialize=lambda: None))
    fake = types.SimpleNamespace(WindowsAutonomyManager=Manager)
    monkeypatch.setitem(real_sys.modules, "windows_client.autonomy", types.ModuleType("windows_client.autonomy"))
    monkeypatch.setitem(real_sys.modules, "windows_client.autonomy.autonomy_manager", fake)
    askers = [threading.Thread(target=da._make_windows_uia) for _ in range(4)]
    for one in askers:
        one.start()
    for one in askers:
        one.join()
    runner, why = da._make_windows_uia()
    assert why == "" and asyncio.run(runner("click", {}, "local"))["success"]
    assert [what for what, _ in seen] == ["建", "动"] and len({thread for _, thread in seen}) == 1
