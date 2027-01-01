"""「打开某某」直接打开,不去屏幕上找图标。

能开的只有三样:网页(http/https)、本机已有的文件或文件夹、开始菜单里有的程序(按名字找,中英文都按系统里显示的名字)。
可以运行的文件(.exe、.bat、.ps1……)、网络共享、别的协议、带参数的命令都不从这里开:屏幕上看到的字会进模型,
这一招不能变成「念一句话就跑一段程序」。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from typing import Dict, Tuple

logger = logging.getLogger("Galaxy.Opening")

_RUNS = frozenset(
    "exe com bat cmd ps1 psm1 psd1 ps1xml vbs vbe js jse ws wsf wsh wsc sct hta msi msp mst msc msix appx appinstaller "
    "scr pif cpl reg inf lnk url scf library-ms settingcontent-ms diagcab application gadget jar jnlp py pyw pyz sh "
    "dll ocx chm hlp iso img vhd vhdx one xll docm xlsm pptm dotm xltm".split()
)

#: 程序名(小写)→ 怎么叫它起来。问系统要一次要一两秒,这个进程里只问一次;没找到时再问一次(可能刚装上)。
_apps: Dict[str, str] = {}


def _ask_windows() -> Dict[str, str]:
    """开始菜单里的全部程序(装的、商店的都在)。"""
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
    )
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    found = json.loads(out.stdout.decode("utf-8", "replace") or "[]")
    found = found if isinstance(found, list) else [found]
    return {str(a["Name"]).casefold(): "shell:AppsFolder\\" + str(a["AppID"]) for a in found if a.get("AppID")}


def _find_app(name: str) -> str:
    """名字一样的优先,其次开头一样的,再次包含的;同样合适取名字最短的。"""
    name = re.sub(r"\.exe$", "", name.casefold())
    for fits in (name.__eq__, lambda n: n.startswith(name), lambda n: name in n):
        if hits := sorted(filter(fits, _apps), key=len):
            return _apps[hits[0]]
    return ""


def what_to_open(target: str) -> Tuple[str, str]:
    """``(交给系统打开的东西, 打不开的原因)``。会去问系统,别在事件循环里直接调。"""
    target = target.strip().strip('"')
    if not target:
        return "", "没说要打开什么"
    if re.match(r"https?://[^\s]+$", target, re.I):
        return target, ""
    if re.match(r"(www\.)?[\w-]+(\.[\w-]+)*\.(com|cn|net|org|io|ai|gov|edu|app|dev)(/\S*)?$", target, re.I):
        return "https://" + target, ""
    if target.startswith(("\\\\", "//")):
        return "", "网络共享上的东西不从这里打开"
    if re.match(r"[a-z]:[\\/]|~|/", target, re.I):
        path = os.path.realpath(os.path.expanduser(target))
        if path.startswith("\\\\") and not path.startswith("\\\\?\\"):
            return "", "网络共享上的东西不从这里打开"
        if not os.path.exists(path):
            return "", f"没有这个文件或文件夹:{target}"
        if os.path.isfile(path) and os.path.splitext(path.rstrip(" ."))[1].lstrip(".").casefold() in _RUNS:
            return "", "这是能运行的文件,不从这里打开;是装好的程序就用它的名字"
        return path, ""
    if re.search(r"[\\/:*?\"<>|]", target):
        return "", "只能打开网页、本机的文件或文件夹、装好的程序"
    if sys.platform != "win32":
        return "", "这台电脑上还不能按名字打开程序"
    if not (app := _find_app(target)):
        try:
            _apps.update(_ask_windows())
        except Exception as exc:  # noqa: BLE001 — 问不到就照实说没找到,它会改在屏幕上找
            logger.info("没问到开始菜单里有哪些程序: %s", exc)
        app = _find_app(target)
    return (app, "") if app else ("", f"开始菜单里没有叫「{target}」的程序,在屏幕上找找看")


__all__ = ["what_to_open"]
