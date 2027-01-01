"""后端意外退出就自己拉起来 —— ``python main.py`` 本身就带着,不管从哪儿启动(双击、开机自启、桌面外壳)。

``main.py`` 起来后分成两个进程:外面这个只负责看着,里面那个才是整套系统。里面的意外没了(段错误、内存不够被
系统杀、没接住的异常),外面的过一会儿再拉一个;做到一半的事由 ``core/carry_on.py`` 接着做。

这些情况**不**拉:你自己关的(Ctrl+C、``stop.bat`` / ``stop.sh``、托盘)、参数或环境不对、一起来就退出的
(再拉也是一样的结果)、短时间里连着崩了好几次的。

外面的没了,里面的也跟着收:不留一个没人管、又占着端口的后端。
"""

from __future__ import annotations

import faulthandler
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any, List, Optional

from launcher.record import EXIT_AGAIN

ROOT = Path(__file__).resolve().parent.parent
PID_FILE = ROOT / ".backend.pid"
#: 这一次的,每次启动重写;历次的在 CRASHES
NATIVE_LOG = ROOT / "logs" / "native_crash.txt"
CRASHES = ROOT / "logs" / "crashes" / "backend.log"
_native: Optional[IO[str]] = None

_PARENT = "GALAXY_KEEP_ALIVE_PARENT"

#: 起来不到这么久就以 1 退出的,是没启动成功,不是崩了
STARTED_S = 60.0
#: 撑过这么久,之前崩的次数就不算了
STEADY_S = 600.0
#: 第几次拉之前等多久;用完就不再拉
WAITS_S = (1.0, 3.0, 10.0, 30.0, 60.0)
#: 正常结束、参数 / 端口 / 环境不对(launcher/record.py)、被 Ctrl+C 停下。没有 3:缺依赖在外面就停了,走不到里面;
#: 里面以 3 退出的是原生库 abort() —— Windows 上它的退出码就是 3,以前被当成「自己要退的」,一声不响整个没了
_ON_PURPOSE = frozenset({0, 2, 4, 5, 130, 143, -signal.SIGINT, -signal.SIGTERM, 0xC000013A})


def crashed(code: int, up_s: float) -> bool:
    """这次退出是不是意外。"""
    return code not in _ON_PURPOSE and not (code == 1 and up_s < STARTED_S)


#: 没有 Python 异常可看的那几种死法
_MEANS = {
    0xC0000005: "原生代码访问了不该访问的内存",
    0xC0000374: "原生代码把内存写坏了",
    0xC0000409: "原生代码自己中止",
    0xC00000FD: "栈溢出",
    0xC0000017: "内存不够",
    3: "原生代码自己中止",
    -signal.SIGABRT: "原生代码自己中止",
    -signal.SIGSEGV: "原生代码访问了不该访问的内存",
    -9: "被系统或别人强行结束(多半是内存不够)",
}


def _catch_native_crashes() -> None:
    """原生库里崩掉没有 Python 异常,日志里一个字都没有:让 faulthandler 在死前把每个线程停在哪写下来。"""
    global _native
    try:
        NATIVE_LOG.parent.mkdir(exist_ok=True)
        _native = open(NATIVE_LOG, "w", encoding="utf-8")  # noqa: SIM115 —— 进程活着就得开着
        faulthandler.enable(_native, all_threads=True)
    except OSError:
        pass


def what_happened(code: int, up_s: float) -> str:
    """这次怎么死的:一句话给屏幕,连同当时的栈记进 ``logs/crashes/backend.log``。"""
    try:
        trace = NATIVE_LOG.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        trace = ""
    said = _MEANS.get(code, "没接住的异常,或某个组件自己退出了;原因在上面几行和 logs/lumiv.log" if code == 1 else "")
    at = re.search(r'File "([^"]+)", line (\d+) in (\S+)', trace[max(0, trace.find("Current thread")) :])
    if at:
        said += f",停在 {Path(at[1]).name}:{at[2]} {at[3]}"
    try:
        CRASHES.parent.mkdir(parents=True, exist_ok=True)
        with open(CRASHES, "a", encoding="utf-8") as book:
            book.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 退出码 {code} 运行了 {int(up_s)} 秒 {said}\n{trace}\n\n")
    except OSError:
        pass
    return said.strip(",")


def _command() -> List[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, *sys.argv[1:]]
    return [sys.executable, str(ROOT / "main.py"), *sys.argv[1:]]


def has_a_keeper() -> bool:
    """这个进程是不是外面那个拉起来的(只看,不拿走记号)。"""
    return bool(os.environ.get(_PARENT))


def is_the_backend() -> bool:
    """这个进程是不是里面那个。是的话顺带开始盯着外面那个。"""
    parent = os.environ.pop(_PARENT, "")  # 拿走:它启动的别的进程(桌面外壳再拉的后端)不该当自己也有人看着
    if not parent:
        return False
    _catch_native_crashes()
    os.environ["GALAXY_BACKEND_PID"] = parent  # 桌面窗口比网关先起来:看这个号还在,就等着,不自己再拉一套后端
    threading.Thread(target=_leave_with, args=(int(parent),), name="keep-alive-parent", daemon=True).start()
    return True


def leave(code: int, wait_s: float = 3.0) -> int:
    """该收的都收完了,要退了:工作线程里还有下到一半的东西(几百 MB 的模型)也不等它,下次接着下。

    以前停在这里:屏幕上说「已停止」,进程却赖着,直到下载完(或者断)才走。
    """

    def _anyway() -> None:
        time.sleep(wait_s)
        logging.shutdown()
        os._exit(code)

    threading.Thread(target=_anyway, name="leave-anyway", daemon=True).start()
    return code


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

    tries, code = 0, 0
    os.chdir(ROOT)  # 开机自启时系统给的当前目录是 System32:数据、日志都是按当前目录找的
    _write_pid()
    try:
        while True:
            env = {**os.environ, _PARENT: str(os.getpid()), "GALAXY_PYTHON_EXECUTABLE": sys.executable}
            if code == EXIT_AGAIN:
                env["GALAXY_PICKING_UP"] = "1"
            started = time.monotonic()
            backend[0] = subprocess.Popen(_command(), env=env)
            if asked_to_stop:
                backend[0].terminate()
            code = wait(backend[0])
            up_s = time.monotonic() - started
            if code == EXIT_AGAIN and not asked_to_stop:  # 后台装好了新的依赖(launcher/later.py):马上重新起
                continue
            if asked_to_stop or not crashed(code, up_s):
                return code if code >= 0 else 128 - code
            tries = 1 if up_s >= STEADY_S else tries + 1
            why = what_happened(code, up_s)
            if tries > len(WAITS_S):
                say(f"后端连着崩了 {tries} 次(最后一次退出码 {code}:{why}),不再自动拉起;看 logs/crashes/backend.log")
                return code if code >= 0 else 128 - code
            say(f"后端意外退出(退出码 {code},运行了 {int(up_s)} 秒){why},{WAITS_S[tries - 1]:.0f} 秒后重新拉起")
            again_at = time.monotonic() + WAITS_S[tries - 1]
            while time.monotonic() < again_at:
                if asked_to_stop:
                    return 130
                time.sleep(0.1)
    finally:
        _clear_pid()


def wait(proc: subprocess.Popen) -> int:
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:  # 信号处理器装上之前按下的那一下
            continue


def lives_in(proc: Any, folder: Path) -> bool:
    return os.path.normcase(proc.cwd()) == os.path.normcase(str(folder))


def _ours(proc: Any) -> bool:
    """只认 Python 自己,不认替它套了一层的(``nohup python main.py`` 之类):停那一层,里面的听不见。"""
    if getattr(sys, "frozen", False):
        return lives_in(proc, ROOT)
    parts = proc.cmdline()
    python = bool(parts) and "python" in Path(parts[0]).name.lower()
    return python and any(Path(part).name == "main.py" for part in parts) and lives_in(proc, ROOT)


def _is_backend(proc: Any) -> bool:
    import psutil

    try:
        return _ours(proc)
    except (OSError, psutil.Error):
        return False


def whole(proc: Any) -> Any:
    """这个进程属于这里的一套 Galaxy 的话,返回那一套最外面的进程;不是就是 ``None``。"""
    import psutil

    found = None
    try:
        while proc is not None and proc.pid != os.getpid() and _ours(proc):
            found, proc = proc, proc.parent()
    except (OSError, psutil.Error):
        pass
    return found


def _recorded() -> int:
    try:
        return int(PID_FILE.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return 0


def running() -> Any:
    """``.backend.pid`` 指的那个进程;没有、或那个号已经是别的程序了,就是 ``None``。"""
    import psutil

    try:
        proc = psutil.Process(_recorded() or -1)
        if _ours(proc) and proc.create_time() <= PID_FILE.stat().st_mtime + 1:
            return proc
    except (OSError, ValueError, psutil.Error):
        pass
    return None


def _write_pid() -> None:
    try:
        if running() is not None:  # 已经有一套在跑:这一个会因为端口被占自己退出,别把那一套的记录盖了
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
    """停掉正在跑的那一套(``main.py --stop``)。返回一句人话。"""
    proc = running()
    if proc is None:
        PID_FILE.unlink(missing_ok=True)
        return ""
    end(proc, wait_s)
    return f"已停止(pid {proc.pid})"


def end(proc: Any, wait_s: float = 25.0) -> None:
    """停掉这个进程和它底下的。先好好说,到时间还在的才强制。"""
    import psutil

    try:
        family = [proc, *proc.children(recursive=True)]
        backend = [p for p in family if p == proc or _is_backend(p)]
        keeper = _recorded()
        for p in family:  # Windows 上没有「好好说」:外面的没了,里面的自己会照正常停机收(_leave_with)
            if p == proc or p.pid == keeper:  # 用系统 Python 启动的会多套一层,停最外面那层传不到看着的那个
                p.terminate()
    except psutil.Error:  # 已经没了(窗口跟着后端一起关的),或者没有权限动它
        return
    _, alive = psutil.wait_procs(backend, timeout=wait_s)
    # 后端收完了,剩下的是它开的窗口:Windows 上窗口不会跟着关,等满也没用(真跑:后端 3.4 秒就收完了,干等到 25 秒)
    _, alive = psutil.wait_procs(family, timeout=0 if alive else 3)
    for left in alive:
        try:
            left.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(alive, timeout=5)  # 真没了才算完:后面的人等着用那个端口
    try:
        if PID_FILE.read_text(encoding="ascii").strip() == str(proc.pid):
            PID_FILE.unlink()
    except OSError:
        pass


__all__ = [
    "crashed",
    "end",
    "has_a_keeper",
    "is_the_backend",
    "leave",
    "lives_in",
    "running",
    "stop",
    "wait",
    "watch",
    "whole",
]
