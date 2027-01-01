"""这台电脑上只跑一份 Galaxy:启动前先看上一份还在不在。

在跑的那份常常看不见 —— 终端关了、桌面窗口自己拉起的后端没有终端。以前再启动一次,就在开端口那一步撞上
(Windows 的 10048),而且后面照样起完一整套,最后写「就绪」。现在(只在 ``main.py`` 外面那个进程里问一次):

* 在跑的就是现在这版代码 —— 把它的窗口叫出来,这一份不起了;
* 在跑的是更新代码之前启动的、或者不应答了 —— 停掉它,起新的;做到一半的事由 ``core/carry_on.py`` 接着做;
* 占着端口的不是 Galaxy —— 说清是谁,不动它。

用不了 ``psutil``(没装上)就什么都不做,交给开端口前的那次检查。
"""

from __future__ import annotations

import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from launcher import keep_alive
from launcher.port_guard import someone_listens

#: 刚启动的那份可能还在热身,多问几下再算它不应答
_ASK_S = (2.0, 4.0, 8.0)


def _code_changed_at() -> float:
    """代码最后一次更新(拉取、切换版本)的时间;不是 git 仓库就是 0。"""
    try:
        # 系统报的进程启动时间最多早一秒:刚更新完马上启动的那份,不留余地会被当成更新之前的,再点一次就白白重启
        return (keep_alive.ROOT / ".git" / "logs" / "HEAD").stat().st_mtime - 2
    except OSError:
        return 0.0


def _listener(port: int) -> Any:
    """在听这个端口的进程;查不到是谁返回 ``None``。"""
    import psutil

    try:
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port and conn.pid:
                return psutil.Process(conn.pid)
    except (OSError, psutil.Error):
        pass
    return None


def _shell() -> Any:
    """上一次留下的桌面窗口;没有返回 ``None``。"""
    import psutil

    from core.electron_launch_guard import already_running, lock_path

    try:
        if already_running():
            proc = psutil.Process(int(Path(lock_path()).read_text(encoding="utf-8")))
            if keep_alive.lives_in(proc, keep_alive.ROOT / "electron"):
                return proc
    except (OSError, ValueError, psutil.Error):
        pass
    return None


def _answers(port: int) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for wait_s in _ASK_S:
        try:
            with opener.open(f"http://127.0.0.1:{port}/health", timeout=wait_s) as resp:
                return resp.status == 200
        except OSError:
            continue
    return False


def _wake_the_window() -> bool:
    from core.lumiv_websocket_bridge import resolve_electron_ipc_port

    port = resolve_electron_ipc_port()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/ipc/wake", method="POST"), timeout=3) as resp:
            return resp.status == 200
    except (OSError, ValueError):
        return False


def make_way(port: int, say: Callable[..., None], open_window: Callable[[], int]) -> Optional[int]:
    """给这一份腾地方。返回 ``None`` 就接着启动;返回数字就到此为止,那是退出码。"""
    try:
        import psutil
    except ImportError:
        return None

    from launcher.record import EXIT_OK, EXIT_PORT_IN_USE

    updated = _code_changed_at()
    holder = _listener(port)
    ours = keep_alive.whole(holder) if holder is not None else keep_alive.running()
    if ours is not None and (holder is not None or not someone_listens(port)):
        old = ours.create_time() < updated
        if not old and holder is None:
            say("Galaxy 正在启动", "ok", f"上一次启动的还没起完(pid {ours.pid}),等它就好")
            return EXIT_OK
        if not old and _answers(port):
            say("Galaxy 已经在跑了", "ok", f"pid {ours.pid};把它的窗口叫出来。想重新启动先运行 stop.bat / stop.sh")
            return EXIT_OK if _wake_the_window() else open_window()
        say("上一次启动的还在后台", "warn", "是更新代码之前启动的,换成新的" if old else "它不应答了,换成新的")
        shell = _shell()
        keep_alive.end(ours)
        if shell is not None:
            keep_alive.end(shell, wait_s=5)
        if someone_listens(port):
            say("停不掉它", "error", f"多半是用管理员身份启动的。在任务管理器里结束 pid {ours.pid},再启动一次")
            return EXIT_PORT_IN_USE
    elif someone_listens(port):
        try:
            who = f"{holder.name()}(pid {holder.pid})" if holder is not None else "另一个程序"
        except psutil.Error:
            who = "另一个程序"
        say(f"端口 {port} 被 {who} 占着", "error", "不是这一套 Galaxy;关掉它,或换个端口:python main.py --port 9010")
        return EXIT_PORT_IN_USE
    else:
        shell = _shell()  # 后端没了、窗口还在:更新过代码的话窗口也是旧的
        if shell is not None and shell.create_time() < updated:
            keep_alive.end(shell, wait_s=5)
    return None


def _port(asked: Optional[int]) -> int:
    from core.port_config import get_service_port  # 和真去开端口的那处(launcher/bootstrap.py)读的是同一个

    return asked or get_service_port("unified_launcher")


def start(asked: Optional[int], say: Callable[..., None], open_window: Callable[[], int]) -> int:
    """``main.py`` 外面那个进程要做的全部:给这一份腾地方,起后端并看着它。返回退出码。"""
    done = make_way(_port(asked), say, open_window)
    return keep_alive.watch(lambda text: say(text, "warn")) if done is None else done


def stop(asked: Optional[int]) -> str:
    """``main.py --stop``:记着的和没记着的都停。返回一句人话,没有在跑的就是空串。"""
    try:
        import psutil  # noqa: F401
    except ImportError:
        return "这个 Python 里还没装依赖,看不了进程;由停止脚本按命令行找"
    return ";".join(filter(None, [keep_alive.stop(), stop_leftovers(_port(asked))]))


def stop_leftovers(port: int) -> str:
    """``.backend.pid`` 没记着、却还在跑的那些。"""
    holder = _listener(port)
    found = [proc for proc in (keep_alive.whole(holder) if holder is not None else None, _shell()) if proc is not None]
    for proc in found:
        keep_alive.end(proc)
    return f"已停止(pid {'、'.join(str(proc.pid) for proc in found)})" if found else ""


__all__ = ["make_way", "start", "stop", "stop_leftovers"]
