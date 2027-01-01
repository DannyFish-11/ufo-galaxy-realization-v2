"""先起来,剩下的边跑边装。

第一次启动(或更新代码多了依赖)时,``launcher/first_run.py`` 在前面只装启动必需的那几个;其余的、桌面窗口要的
Node.js 和 Electron,等系统起来以后在后台下,屏幕上不刷。装好了挑你没在用的时候把后端重新起一遍接上 ——
窗口不关,做到一半的事由 ``core/carry_on.py`` 接着做。

只在里面那个后端进程里用(见 ``launcher/keep_alive.py``)。
"""

from __future__ import annotations

import asyncio
import atexit
import importlib
import io
import logging
import os
import re
import subprocess
import sys
from typing import Any, Awaitable, Callable, List, Optional, Sequence

from launcher import deps, first_run
from launcher.ui import step

logger = logging.getLogger("Galaxy.Later")

#: 连着看几次都没人在用,才重新起
_QUIET_TIMES = 3
_LOOK_EVERY_S = 5.0

_installer: Optional[subprocess.Popen] = None
_before: List[str] = []


# ── 装 ───────────────────────────────────────────────────────────────────────


def begin(argv: Sequence[str]) -> None:
    """有没装的就开始在后台装。"""
    global _installer, _before
    _before = first_run.wanted(argv)
    if not _before:
        return
    quiet = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    _installer = subprocess.Popen(  # type: ignore[call-overload]
        [sys.executable, "-m", "launcher.first_run", *(["--backend"] if not first_run.wants_a_window(argv) else [])],
        cwd=str(first_run.ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **quiet,
    )
    atexit.register(_stop_installing)


def installing() -> bool:
    return _installer is not None and _installer.poll() is None


def on_its_way(pip_name: str) -> bool:
    """这个包正在后台装:现在用不了不是坏了,是还没到。"""
    return installing() and _same_name(pip_name) in {_same_name(need) for need in _before}


def _same_name(need: str) -> str:
    """``huggingface_hub>=0.20`` 和 ``huggingface-hub`` 是同一个包(pip 不分大小写、横线、下划线、点)。"""
    return re.sub(r"[-_.]+", "-", re.match(r"[\w.-]*", need.strip()).group()).lower()  # type: ignore[union-attr]


def _stop_installing() -> None:
    """后端关了就不接着装:下次启动会从断的地方接着来。"""
    import psutil

    if _installer is None or not installing():
        return
    try:
        family = [*psutil.Process(_installer.pid).children(recursive=True), psutil.Process(_installer.pid)]
    except psutil.Error:
        return
    for proc in family:
        try:
            proc.kill()
        except psutil.Error:
            pass


# ── 窗口 ─────────────────────────────────────────────────────────────────────


def window_needs_a_download() -> bool:
    """桌面窗口要的东西还没下来,但是下得来。"""
    from launcher import shell

    if os.environ.get("GALAXY_SKIP_ELECTRON", "").strip() == "1":
        return False
    health = shell.diagnose()
    if health.lock_held or health.tauri_binary or not health.electron_dir_exists:
        return False
    return (installing() and first_run.NODE in _before) if health.npm_path is None else health.needs_install


async def open_window(open_it: Callable[[], Awaitable[bool]]) -> None:
    """把窗口要的下好再打开。先等 Node.js(在后台那批的最前面),再装 Electron。"""
    from launcher import shell

    while not first_run.has_node() and installing():
        await asyncio.sleep(1)
        importlib.invalidate_caches()
    first_run.find_node()
    done = await asyncio.to_thread(deps.npm_install, shell.ELECTRON_DIR)
    if not done.ok:
        logger.warning("桌面窗口要的依赖没装上: %s", done.stderr_tail)
    if await open_it():
        step("桌面窗口下好了,已经打开", "ok")
    else:
        step("桌面窗口没开成", "warn", f"{done.stderr_tail or '看 logs/electron.log'};下次启动会再试")


# ── 接上 ─────────────────────────────────────────────────────────────────────


def _in_use() -> bool:
    """有人在等回答、正说着话、手上有事没做完。"""
    from core.ambient_yield import _foreground_busy, _quiet_in_talk
    from core.carry_on import get_unfinished

    quiet = _quiet_in_talk()
    return _foreground_busy() or (quiet is not None and quiet < 60) or bool(get_unfinished().in_hand())


async def pick_up(window: Optional["asyncio.Task[Any]"], again: Callable[[], None]) -> None:
    """等后台那批装完;真的多了东西,就挑没人用的时候 ``again()`` 重新起。"""
    if _installer is None:
        return
    await asyncio.to_thread(_installer.wait)
    importlib.invalidate_caches()
    left = await asyncio.to_thread(deps.missing_requirements)
    if left:
        step(f"没装上: {'、'.join(left)}", "warn", f"详情在 {first_run.LOG};再试一次: python main.py install")
    if not set(_before) - set(left) - {first_run.NODE}:
        return
    if window is not None:
        await asyncio.wait([window])
    calm = 0
    while calm < _QUIET_TIMES:
        await asyncio.sleep(_LOOK_EVERY_S)
        calm = 0 if _in_use() else calm + 1
    step("其余的功能装好了,接上", "ok", "后端重新起一遍,窗口不用关")
    sys.stdout = io.StringIO()  # 停机的那几行不用看:马上就又起来了
    again()


# ── 接上的那一遍,屏幕上只留最后的结果 ────────────────────────────────────────

_screen: Any = None


def picking_up() -> bool:
    """这一遍是不是为了接上刚装好的才起的。"""
    return _screen is not None


def hold_the_screen() -> None:
    """中间的过程刚才已经看过一遍了。没走到最后就退了的,照原样补出来。"""
    global _screen
    if os.environ.pop("GALAXY_PICKING_UP", ""):
        _screen = (sys.stdout, sys.stderr)
        sys.stdout = sys.stderr = io.StringIO()
        atexit.register(release_the_screen, True)


def release_the_screen(show: bool = False) -> None:
    global _screen
    if _screen is None:
        return
    held, (sys.stdout, sys.stderr), _screen = sys.stdout, _screen, None
    if show and isinstance(held, io.StringIO):
        print(held.getvalue(), end="", flush=True)


__all__ = [
    *("begin", "hold_the_screen", "installing", "pick_up", "picking_up"),
    *("on_its_way", "open_window", "release_the_screen", "window_needs_a_download"),
]
