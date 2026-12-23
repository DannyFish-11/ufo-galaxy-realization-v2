"""旧 Windows 客户端退役之后:删掉的不许回来,在用的必须导得进来。

2026-12-23 之前这里还断言一批「一导入就报错的占位文件」和 ``windows_client/_legacy/`` 必须存在;
所有者决定把旧客户端整套删除,那些断言随之反过来。
"""

from __future__ import annotations

import importlib
import pathlib

import pytest

_ROOT = pathlib.Path(__file__).parent.parent
_WC = _ROOT / "windows_client"


@pytest.mark.parametrize(
    "path",
    [
        "main.py",
        "client.py",
        "ui_sidebar.py",
        "desktop_automation.py",
        "windows_mcp_server.py",
        "windows_client_integrated.py",
        "key_listener.py",
        "START_CLIENT.bat",
        "start_galaxy_client.bat",
        "ui",
        "_legacy",
        "status_board_v2",
        "../enhancements/clients",
    ],
)
def test_retired_client_does_not_come_back(path):
    assert not (_WC / path).exists(), f"windows_client/{path} 已退役删除,不该再出现"


def test_device_ingress_imports():
    assert importlib.import_module("windows_client.windows_aip_client") is not None


def test_windows_automation_imports():
    pytest.importorskip("comtypes", reason="Windows 自动化要 comtypes,只在 Windows 上装得上")
    assert importlib.import_module("windows_client.autonomy") is not None


def test_init_names_the_current_direction():
    content = (_WC / "__init__.py").read_text(encoding="utf-8")
    assert "HOST-SPECIFIC LEGACY SHELL" in content
    assert "DesktopPresenceRuntime" in content
    assert "electron/renderer/panel/" in content
