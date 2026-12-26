"""后端意外退出就自己拉起来 —— ``python main.py`` 本身就带着,不管从哪儿启动(双击、开机自启、桌面外壳)。

``main.py`` 起来后分成两个进程:外面这个只负责看着,里面那个才是整套系统。里面的意外没了(段错误、内存不够被
系统杀、没接住的异常),外面的过一会儿再拉一个;做到一半的事由 ``core/carry_on.py`` 接着做。

这些情况**不**拉:你自己关的(Ctrl+C、``stop.bat`` / ``stop.sh``、托盘)、参数或环境不对、一起来就退出的
(再拉也是一样的结果)、短时间里连着崩了好几次的。

外面的没了,里面的也跟着收:不留一个没人管、又占着端口的后端。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, List, Optional

ROOT = Path(__file__).resolve().parent.parent
PID_FILE = ROOT / ".backend.pid"

_PARENT = "GALAXY_KEEP_ALIVE_PARENT"

#: 起来不到这么久就以 1 退出的,是没启动成功,不是崩了
STARTED_S = 60.0
#: 撑过这么久,之前崩的次数就不算了
STEADY_S = 600.0
#: 第几次拉之前等多久;用完就不再拉
WAITS_S = (1.0, 3.0, 10.0, 30.0, 60.0)
#: 正常结束、参数 / 依赖 / 端口 / 环境不对(launcher/record.py)、被 Ctrl+C 停下
_ON_PURPOSE = frozenset({0, 2, 3, 4, 5, 130, 143, -signal.SIGINT, -signal.SIGTERM, 0xC000013A})


def crashed(code: int, up_s: float) -> bool:
    """这次退出是不是意外。"""
    return code not in _ON_PURPOSE and not (code == 1 and up_s < STARTED_S)


def _command() -> List[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, *sys.argv[1:]]
    return [sys.executable, str(ROOT / "main.py"), *sys.argv[1:]]


def is_the_backend() -> bool:
    """这个进程是不是里面那个。是的话顺带开始盯着外面那个。"""
    parent = os.environ.pop(_PARENT, "")  # 拿走:它启动的别的进程(桌面外壳再拉的后端)不该当自己也有人看着
    if not parent:
        return False
    threading.Thread(target=_leave_with, args=(int(parent),), name="keep-alive-parent", daemon=True).start()
    return True


def _leave_with(parent: int) -> None:
    """外面那个没了就照正常停机的路走;走不完也不赖着。"""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x00100000, False, parent)  # SYNCHRONIZE
        if not handle:
            return
        kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0xFFFFFFFF)
        import _thread

        _thread.interrupt_main()
    else:
        while os.getppid() == parent:
            time.sleep(1.0)
        os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(20.0)
    os._exit(130)


def watch(say: Any = print) -> int:
    """外面那个进程:起一个后端看着,返回它最后的退出码。"""
    asked_to_stop = False  # 不用 threading.Event:信号会打断信号处理,连来两下(双击 Ctrl+C)它就锁死自己
    backend: List[Optional[subprocess.Popen]] = [None]

    def _stop(signum: int, _frame: Any) -> None:
        nonlocal asked_to_stop
        asked_to_stop = True
        # Ctrl+C 里面那个自己也收到了;别的停机信号只到这里,转过去
        if signum != signal.SIGINT and backend[0] is not None and backend[0].poll() is None:
            backend[0].terminate()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop)

    tries = 0
    os.chdir(ROOT)  # 开机自启时系统给的当前目录是 System32:数据、日志都是按当前目录找的
    _write_pid()
    try:
        while True:
            env = {**os.environ, _PARENT: str(os.getpid())}
            started = time.monotonic()
            backend[0] = subprocess.Popen(_command(), env=env)
            if asked_to_stop:
                backend[0].terminate()
            code = _wait(backend[0])
            up_s = time.monotonic() - started
            if asked_to_stop or not crashed(code, up_s):
                return code if code >= 0 else 128 - code
            tries = 1 if up_s >= STEADY_S else tries + 1
            if tries > len(WAITS_S):
                say(f"后端连着崩了 {tries} 次(最后一次退出码 {code}),不再自动拉起;看 logs/ 里的日志")
                return code if code >= 0 else 128 - code
            say(f"后端意外退出(退出码 {code},运行了 {int(up_s)} 秒),{WAITS_S[tries - 1]:.0f} 秒后重新拉起")
            again_at = time.monotonic() + WAITS_S[tries - 1]
            while time.monotonic() < again_at:
                if asked_to_stop:
                    return 130
                time.sleep(0.1)
    finally:
        _clear_pid()


def _wait(proc: subprocess.Popen) -> int:
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:  # 信号处理器装上之前按下的那一下
            continue


def _running() -> Any:
    """``.backend.pid`` 指的那个进程;没有、或那个号已经是别的程序了,就是 ``None``。"""
    import psutil

    try:
        proc = psutil.Process(int(PID_FILE.read_text(encoding="ascii")))
        ours = any(Path(part).name == "main.py" for part in proc.cmdline()) or getattr(sys, "frozen", False)
        if ours and proc.cwd() == str(ROOT) and proc.create_time() <= PID_FILE.stat().st_mtime + 1:
            return proc
    except (OSError, ValueError, psutil.Error):
        pass
    return None


def _write_pid() -> None:
    try:
        if _running() is not None:  # 已经有一套在跑:这一个会因为端口被占自己退出,别把那一套的记录盖了
            return
    except ImportError:
        pass
    try:
        PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass  # 只读目录:停止脚本退回按命令行找


def _clear_pid() -> None:
    try:
        if PID_FILE.read_text(encoding="ascii").strip() == str(os.getpid()):
            PID_FILE.unlink()
    except OSError:
        pass


def stop(wait_s: float = 25.0) -> str:
    """停掉正在跑的那一套(``main.py --stop``)。先好好说,到时间还在的才强制。返回一句人话。"""
    import psutil

    proc = _running()
    if proc is None:
        PID_FILE.unlink(missing_ok=True)
        return ""
    family = [proc, *proc.children(recursive=True)]
    proc.terminate()  # Windows 上没有「好好说」:外面的没了,里面的自己会照正常停机收(_leave_with)
    _, alive = psutil.wait_procs(family, timeout=wait_s)
    for left in alive:
        try:
            left.kill()
        except psutil.Error:
            pass
    PID_FILE.unlink(missing_ok=True)
    return f"已停止(pid {proc.pid})"


__all__ = ["crashed", "is_the_backend", "stop", "watch"]
