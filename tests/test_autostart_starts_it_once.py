"""开机自启:三个平台都只登记 main.py 一份,旧的几份顺手清掉。系统命令和注册表是假的,文件是真的。"""

import sys
import types
from pathlib import Path

import pytest

from launcher import autostart


@pytest.fixture
def ran(monkeypatch):
    out = []
    monkeypatch.setattr(autostart, "_run", lambda *cmd: (out.append(cmd), (True, ""))[1])
    return out


@pytest.fixture
def registry(monkeypatch, ran, tmp_path):
    values = {}

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def delete(_key, name):
        if name not in values:
            raise FileNotFoundError(name)
        del values[name]

    fake = types.SimpleNamespace(
        HKEY_CURRENT_USER=0,
        KEY_WRITE=0,
        REG_SZ=1,
        CreateKey=lambda *_: Key(),
        OpenKey=lambda *_: Key(),
        SetValueEx=lambda _k, name, _r, _t, value: values.__setitem__(name, value),
        DeleteValue=delete,
    )
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(autostart.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return values


def test_it_starts_a_file_that_exists():
    assert Path(autostart.command()[1]).is_file() and autostart.command()[1].endswith("main.py")


def test_windows_registers_one_and_clears_the_old_ones(registry, ran, tmp_path):
    startup = tmp_path / "Microsoft/Windows/Start Menu/Programs/Startup"
    startup.mkdir(parents=True)
    for name in ("Galaxy.lnk", "GalaxyV2AI.lnk", "别人的.lnk"):
        (startup / name).write_text("")
    registry["GalaxyV2AITray"] = "旧的托盘"
    ok, _ = autostart.install()
    assert ok and list(registry) == ["GalaxyV2AI"] and "main.py" in registry["GalaxyV2AI"]
    assert [p.name for p in startup.iterdir()] == ["别人的.lnk"]
    assert ("schtasks", "/Delete", "/TN", "GalaxyDaemon", "/F") in ran
    assert autostart.uninstall()[0] and registry == {}
    assert autostart.uninstall()[0]


@pytest.mark.parametrize(
    "platform, folder, old",
    [
        ("linux", ".config/systemd/user", "galaxy-daemon.service"),
        ("darwin", "Library/LaunchAgents", "com.galaxy.daemon.plist"),
    ],
)
def test_linux_and_mac(monkeypatch, ran, tmp_path, platform, folder, old):
    monkeypatch.setattr(autostart.sys, "platform", platform)
    where = tmp_path / folder
    where.mkdir(parents=True)
    (where / old).write_text("旧的")
    for _ in range(2):
        ok, path = autostart.install(tmp_path)
    assert ok and [str(p) for p in where.iterdir()] == [path]
    assert str(autostart.ROOT / "main.py") in Path(path).read_text(encoding="utf-8")
    assert autostart.uninstall(tmp_path)[0] and list(where.iterdir()) == []
    assert autostart.uninstall(tmp_path)[0]


def test_the_mac_file_is_a_real_plist():
    import plistlib

    assert plistlib.loads(autostart._plist().encode())["ProgramArguments"] == autostart.command()


def test_it_says_why_when_it_did_not_work(monkeypatch, tmp_path):
    monkeypatch.setattr(autostart.sys, "platform", "linux")
    monkeypatch.setattr(autostart, "_run", lambda *cmd: (False, "没有 systemd"))
    assert autostart.install(tmp_path) == (False, "没有 systemd")
