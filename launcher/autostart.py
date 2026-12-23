"""开机自启 —— 登录后把 ``main.py`` 带起来(``python main.py --autostart`` / ``--autostart-remove``)。

- Windows: 当前用户的注册表 Run 项
- Linux:   systemd 用户单元
- macOS:   LaunchAgent

只登记 ``main.py`` 这一个:托盘是它自己带的,崩了重新拉也是它自己管(``launcher/keep_alive.py``),系统这边
只负责开机时带起来一次。以前登记过的别的几份(单独的守护进程、单独的托盘、启动文件夹里的快捷方式)装的时候
一并清掉,不然开机会起两套。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "GalaxyV2AI"
UNIT_NAME = "galaxy.service"
PLIST_LABEL = "com.galaxy.desktop"

_OLD_RUN_NAMES = ("GalaxyV2AITray",)
_OLD_SHORTCUTS = ("Galaxy.lnk", "GalaxyV2AI.lnk")
_OLD_TASK = "GalaxyDaemon"
_OLD_UNIT = "galaxy-daemon.service"
_OLD_PLIST = "com.galaxy.daemon"


def command() -> List[str]:
    """开机要执行的命令。Windows 上优先 ``pythonw.exe``:没有黑窗口。"""
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.with_name("pythonw.exe").exists():
        exe = exe.with_name("pythonw.exe")
    return [str(exe), str(ROOT / "main.py")]


def install(home: Optional[Path] = None) -> Tuple[bool, str]:
    """登记(再装一次就是更新)。返回(成没成,登记在哪 / 为什么没成)。"""
    home = home or Path.home()
    _remove_old(home)
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, " ".join(f'"{c}"' for c in command()))
        except OSError as exc:
            return False, str(exc)
        return True, f"注册表 HKCU\\{RUN_KEY}\\{RUN_NAME}"
    path = _file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        path.write_text(_plist(), encoding="utf-8")
        ok, said = _run("launchctl", "load", "-w", str(path))
    else:
        path.write_text(_unit(), encoding="utf-8")
        _run("systemctl", "--user", "daemon-reload")
        ok, said = _run("systemctl", "--user", "enable", UNIT_NAME)
    return ok, str(path) if ok else said


def uninstall(home: Optional[Path] = None) -> Tuple[bool, str]:
    """取消(没登记过也没关系)。"""
    home = home or Path.home()
    _remove_old(home)
    if sys.platform == "win32":
        return _drop_run_value(RUN_NAME), RUN_NAME
    path = _file(home)
    _drop_file(path, UNIT_NAME)
    return not path.exists(), str(path)


def _file(home: Path, name: str = "") -> Path:
    if sys.platform == "darwin":
        return home / "Library" / "LaunchAgents" / f"{name or PLIST_LABEL}.plist"
    return home / ".config" / "systemd" / "user" / (name or UNIT_NAME)


def _unit() -> str:
    return f"""[Unit]
Description=Galaxy
After=network-online.target graphical-session.target

[Service]
WorkingDirectory={ROOT}
ExecStart={" ".join(f'"{c}"' for c in command())}

[Install]
WantedBy=default.target
"""


def _plist() -> str:
    args = "".join(f"<string>{escape(c)}</string>" for c in command())
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{PLIST_LABEL}</string>
    <key>ProgramArguments</key><array>{args}</array>
    <key>WorkingDirectory</key><string>{escape(str(ROOT))}</string>
    <key>RunAtLoad</key><true/>
</dict>
</plist>
"""


def _remove_old(home: Path) -> None:
    if sys.platform == "win32":
        for name in _OLD_RUN_NAMES:
            _drop_run_value(name)
        startup = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup"
        for name in _OLD_SHORTCUTS:
            (startup / name).unlink(missing_ok=True)
        _run("schtasks", "/Delete", "/TN", _OLD_TASK, "/F")
    elif sys.platform == "darwin":
        _drop_file(_file(home, _OLD_PLIST), "")
    else:
        _drop_file(_file(home, _OLD_UNIT), _OLD_UNIT)


def _drop_file(path: Path, unit: str) -> None:
    if not path.exists():
        return
    if sys.platform == "darwin":
        _run("launchctl", "unload", "-w", str(path))
    else:
        _run("systemctl", "--user", "disable", unit)
    path.unlink()
    if sys.platform != "darwin":
        _run("systemctl", "--user", "daemon-reload")


def _drop_run_value(name: str) -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_WRITE) as key:
            winreg.DeleteValue(key, name)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


def _run(*cmd: str) -> Tuple[bool, str]:
    try:
        done = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return done.returncode == 0, (done.stdout + done.stderr).strip()[:300]


__all__ = ["command", "install", "uninstall"]
