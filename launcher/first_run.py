"""从克隆到能跑:打出横幅、挑对 Python、把启动必需的依赖补上。``main.py`` 一上来先走这里。

克隆下来只有一条路:``start.bat`` / ``./start.sh`` / ``python main.py``,哪个都一样。这里只装启动必需的那几个,
其余的和 Node.js 等系统起来以后在后台装(``launcher/later.py``)。以后每次只看一眼装没装齐(几十毫秒);
更新代码多了依赖,也是这样自己补。

用哪个 Python:

* 你自己开着的虚拟环境、或者已经装齐了的那个 —— 就用它;
* 仓库里的 ``.venv`` 已经装过 —— 换到它;
* 都不是 —— 建 ``.venv``,装在里面。不往系统的 Python 里装:会和别的项目打架,新的 Linux 也不让装。

只用标准库:它跑的时候依赖还一个都没装。
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Iterator, List, Optional, Sequence, Tuple

from launcher import deps, keep_alive
from launcher.record import EXIT_DEPENDENCY, EXIT_OK

#: 横幅打过了(换进虚拟环境、崩了重来都会再走一遍这里)
_SHOWN = "GALAXY_BANNER_SHOWN"
ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / ".venv"
LOG = ROOT / "logs" / "install.log"

#: 没有 Node.js 时用 pip 装一份:桌面窗口(Electron)要它,和别的依赖走同样的源,不用另外下安装包
NODE = "nodejs-wheel-binaries>=22"

#: 只看一眼就退的那些:不为它们装东西
_JUST_LOOKING = (
    *("-h", "--help", "--version", "--check-only", "--status", "--stop", "--docker-full", "--autostart-remove"),
    *("nodes", "doctor"),
)

#: 做完一件事就退的:不打横幅
_ONE_THING = ("install", "--check", "--setup", "--desktop-only", "--frontend", "--autostart")

#: 先装这份里的,够起来用;``nats-py`` 是后端和设备通信要的,网关镜像不用,所以不在那份里
_FIRST = ROOT / "requirements-core.txt"
_AND = ("nats-py",)

#: 少了这些就起不来
_MUST = ("fastapi", "pydantic", "uvicorn", "httpx", "numpy", "psutil", "python-dotenv")

#: 一次装很多、网又慢的时候要留够;真卡住由 pip 自己的单次超时管
_TIMEOUT_S = 3 * 3600


def get_ready(argv: Sequence[str]) -> Optional[int]:
    """返回 ``None`` 就接着往下走;返回数字就到此为止,那是退出码。"""
    if getattr(sys, "frozen", False) or keep_alive.has_a_keeper():
        return None
    if sys.maxsize < 2**32:
        _say("这是 32 位的 Python,很多依赖没有 32 位版本。请装 64 位的: https://www.python.org/downloads/", "✗")
        return EXIT_DEPENDENCY
    looking = any(arg in _JUST_LOOKING for arg in argv)
    if not looking and not any(arg in _ONE_THING for arg in argv):
        _show_banner()
    other = _other_python(create=not looking)
    if other is not None:
        return _hand_over(other, argv)
    if not looking and not _install_what_is_missing(argv, everything="install" in argv):
        return EXIT_DEPENDENCY
    find_node()
    return None


def _show_banner() -> None:
    """一启动就出来,别的都在它后面。换 Python、后端崩了重新拉起,都不再打第二遍。"""
    if os.environ.get(_SHOWN):
        return
    os.environ[_SHOWN] = "1"
    from core.ascii_art import print_banner, print_powershell_hint

    print_powershell_hint()  # 讲的是字体、列宽不对横幅会画烂,所以在它前面
    print_banner()
    sys.stdout.flush()


# ── 用哪个 Python ────────────────────────────────────────────────────────────


def _in_its_own_environment() -> bool:
    conda = os.environ.get("CONDA_DEFAULT_ENV", "base") != "base" and os.environ.get("CONDA_PREFIX") == sys.prefix
    return sys.prefix != sys.base_prefix or conda


#: 装过这一套的痕迹:别的项目很少会同时有这两个包
_TRACES = ("fastapi", "nats")


def _used_here() -> bool:
    if Path(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED").exists():  # 新的 Linux:系统的 Python 不让 pip 装
        return False
    return all(importlib.util.find_spec(name) is not None for name in _TRACES)


def _used_in_venv() -> bool:
    packages = "Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages"
    return all(any(VENV.glob(f"{packages}/{name}")) for name in _TRACES)


def _venv_python() -> Path:
    return VENV / "Scripts" / "python.exe" if os.name == "nt" else VENV / "bin" / "python"


def _works(python: Path) -> bool:
    """光看文件在不在不够:建它的那个 Python 卸了、升级了,文件还在、跑不起来。"""
    if not python.exists():
        return False
    try:
        return subprocess.run([str(python), "-c", "import pip"], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _other_python(create: bool) -> Optional[Path]:
    """该换到的那个 Python;现在这个就行返回 ``None``。"""
    if _in_its_own_environment() or not deps.missing_requirements():
        return None
    python = _venv_python()
    if _used_in_venv() and _works(python):
        return python
    if _used_here() or not create:
        return None
    if not _works(python) and not _make_venv():
        return None
    return python


def _make_venv() -> bool:
    _say("第一次启动:建虚拟环境 .venv" if not VENV.exists() else ".venv 已经不能用了,重新建")
    done = subprocess.run(
        [sys.executable, "-m", "venv", "--clear", str(VENV)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if done.returncode == 0:
        return True
    why = (done.stdout + done.stderr).strip().splitlines()
    _say(f"建不成,改装进现在这个 Python。原因: {why[-1] if why else done.returncode}", "✗")
    if sys.platform.startswith("linux"):
        _say("Debian / Ubuntu 上多半是少了这个包: sudo apt install python3-venv", " ")
    return False


def _hand_over(python: Path, argv: Sequence[str]) -> int:
    """换到那个 Python 重新来一遍。"""
    command = [str(python), str(ROOT / "main.py"), *argv]
    if os.name != "nt":
        sys.stdout.flush()
        os.execv(command[0], command)
    return keep_alive.wait(subprocess.Popen(command))  # Windows 没有真正的 exec:在外面等着它


# ── 装依赖 ───────────────────────────────────────────────────────────────────


def _install_what_is_missing(argv: Sequence[str], everything: bool) -> bool:
    """启动必需的补上(``install`` 是全部)。返回能不能接着启动。"""

    def need() -> List[str]:
        if everything:
            return wanted(argv, again=True)
        first = {_name(line).lower() for line in _FIRST.read_text(encoding="utf-8").splitlines()}
        return [req for req in wanted(argv) if _name(req).lower() in first or _name(req) in _AND]

    if not need():
        return True
    with _one_at_a_time():
        now = need()  # 等别的窗口装完的工夫,可能已经齐了
        if not now:
            return True
        if len(now) <= 5:
            _say(f"补装 {'、'.join(now)}")
        else:
            _say("装依赖,要几分钟,看网速" if everything else "第一次启动:先装启动要用的,其余的起来以后在后台装")
        started = time.monotonic()
        with _progress() as tell:
            left = _put_in(now, tell)
    if not left:
        _say(f"装好了,用了 {_clock(time.monotonic() - started)}", "✓")
        return True
    _say(f"没装上: {'、'.join(left)}", "⚠")
    _say(f"详情在 {LOG};想再试一次: python main.py install", " ")
    missing = [name for name in map(_name, left) if name in _MUST]
    if missing:
        _say("缺了启动必需的,先停在这里。多半是网络:换个网络,或者用 GALAXY_PIP_INDEX 指定一个 pip 源", "✗")
    return not missing


def install_the_rest(argv: Sequence[str]) -> None:
    """后台那一份(``python -m launcher.first_run``):不上屏,过程在 ``logs/install.log``。"""
    with _one_at_a_time(quiet=True):
        need = wanted(argv)
        for batch in ([req for req in need if req == NODE], [req for req in need if req != NODE]):  # 窗口等着 Node.js
            if batch:
                _put_in(batch, lambda _secs, _note: None)


def say_how_the_install_went() -> int:
    """``python main.py install`` 的结果。装已经在 :func:`get_ready` 里做完了,和正常启动同一条路。

    那一步只看装没装过;装过却用不了的(文件坏了、装到一半被打断),在这里重新下一份。
    """
    from launcher import ui

    left = deps.missing_requirements()
    if left:
        ui.step("还缺", "error", "、".join(left))
        return EXIT_DEPENDENCY
    wanted_modules = {**deps.platform_core_modules(), **deps.VOICE_MODULES}
    unusable = deps.probe_missing(wanted_modules)
    if unusable:
        ui.step("装过但用不了,重新下一份", "doing", "、".join(unusable))
        deps.reinstall(list(unusable))
        importlib.invalidate_caches()
        unusable = deps.probe_missing(wanted_modules)
    for name, why in unusable.items():
        spare = deps.NICE_TO_HAVE.get(name)
        ui.step(f"{name} 还是用不了", "warn" if spare else "error", f"{why}({spare})" if spare else why)
    if set(unusable) - set(deps.NICE_TO_HAVE):
        return EXIT_DEPENDENCY
    ui.step("依赖齐了", "ok", "启动: python main.py")
    return EXIT_OK


def _put_in(need: List[str], tell: deps.Progress) -> List[str]:
    """装这些,返回没装上的。"""
    if importlib.util.find_spec("pip") is None:
        subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"], capture_output=True)
    _mind_the_index_in_env_file()
    cannot, unreachable = _install(need, deps.quickest_first(deps.pip_index_candidates()), tell)
    _give_up_on(cannot, need)
    return cannot + unreachable


def _mind_the_index_in_env_file() -> None:
    """``GALAXY_PIP_INDEX`` 写在 ``.env`` 里也算数:这时候 ``.env`` 还没读(读它要用的包还没装)。"""
    try:
        lines = (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "GALAXY_PIP_INDEX" and value.strip() and not value.lstrip().startswith("#"):
            os.environ.setdefault("GALAXY_PIP_INDEX", value.split(" #")[0].strip().strip("\"'"))


def wanted(argv: Sequence[str], again: bool = False) -> List[str]:
    """还缺的。上次就装不了的不算,``again`` 才算。"""
    need = deps.missing_requirements()
    if wants_a_window(argv) and not has_node():
        need.append(NODE)
    given_up = [] if again else _given_up()
    return [req for req in need if req not in given_up]


def _install(need: List[str], indexes: Sequence[Optional[str]], tell: deps.Progress) -> Tuple[List[str], List[str]]:
    """返回(装不了的, 网不通没下来的)。

    一次全装;其中一个装不了,pip 会一个都不装 —— 那就对半分着装,直到只剩装不了的那几个。
    """
    done = deps.pip_install(need, timeout=_TIMEOUT_S, on_progress=tell, log=LOG, indexes=indexes)
    if done.ok:
        return [], []
    if len(need) == 1:
        no_such = done.stopped_early or "No matching distribution" in done.stderr_tail
        return (need, []) if no_such and deps.someone_answers(indexes) else ([], need)
    if not done.stopped_early and not deps.someone_answers(indexes):
        return [], need
    half = len(need) // 2
    first, second = _install(need[:half], indexes, tell), _install(need[half:], indexes, tell)
    return first[0] + second[0], first[1] + second[1]


def _name(req: str) -> str:
    """``uvicorn[standard]>=0.27`` → ``uvicorn``"""
    return next((req[:at] for at, char in enumerate(req) if not (char.isalnum() or char in "-_.")), req)


def _given_up_file() -> Path:
    return Path(sys.prefix) / "galaxy-not-installed.txt"


def _given_up() -> List[str]:
    """上次就装不了的:不每次启动都再试一遍。记在那个 Python 自己的目录里,重建环境就一起没了。"""
    try:
        python, *reqs = _given_up_file().read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return []
    return reqs if python == sys.version.split()[0] else []


def _give_up_on(cannot: List[str], tried: List[str]) -> None:
    keep = [req for req in _given_up() if req not in tried] + [req for req in cannot if _name(req) not in _MUST]
    try:
        if keep:
            _given_up_file().write_text("\n".join([sys.version.split()[0], *keep]), encoding="utf-8")
        else:
            _given_up_file().unlink(missing_ok=True)
    except OSError:
        pass  # 没有权限写那个目录:下次启动会再试一遍


@contextmanager
def _one_at_a_time(quiet: bool = False) -> Iterator[None]:
    """双击了两次:后一个等前一个装完。锁跟着进程走,被杀了也不会留下。"""
    LOG.parent.mkdir(exist_ok=True)
    with open(LOG.with_name("install.lock"), "a+", encoding="utf-8") as lock:
        told = quiet
        while not _try_lock(lock):
            if not told:
                _say("另一个窗口正在装,等它装完")
                told = True
            time.sleep(1)
        yield


def _try_lock(lock: IO[str]) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


# ── Node.js ──────────────────────────────────────────────────────────────────


def wants_a_window(argv: Sequence[str]) -> bool:
    if "--backend" in argv or os.environ.get("GALAXY_SKIP_ELECTRON", "").strip() == "1":
        return False
    return not sys.platform.startswith("linux") or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def has_node() -> bool:
    return bool(shutil.which("node") and shutil.which("npm")) or importlib.util.find_spec("nodejs_wheel") is not None


def find_node() -> None:
    """系统里没有 Node.js 而 pip 装过一份:让后面的都找得到它。"""
    if shutil.which("node") and shutil.which("npm"):
        return
    spec = importlib.util.find_spec("nodejs_wheel")
    if spec is None or not spec.origin:
        return
    home = Path(spec.origin).parent
    node = home / "node.exe" if os.name == "nt" else home / "bin" / "node"
    shims = Path(sys.prefix) / "galaxy-node"  # 它自带的 npm 入口用不了(Windows 上没有,Linux 上找不到自己的文件)
    shims.mkdir(exist_ok=True)
    for tool in ("npm", "npx"):
        # 写相对路径:批处理按系统代码页读,绝对路径里有中文会读坏
        run = os.path.relpath(node, shims)
        script = os.path.relpath(home / "lib" / "node_modules" / "npm" / "bin" / f"{tool}-cli.js", shims)
        if os.name == "nt":
            (shims / f"{tool}.cmd").write_text(f'@"%~dp0{run}" "%~dp0{script}" %*\n', encoding="utf-8")
        else:
            (shims / tool).write_text(
                f'#!/bin/sh\nd="$(dirname "$0")"\nexec "$d/{run}" "$d/{script}" "$@"\n', encoding="utf-8"
            )
            (shims / tool).chmod(0o755)
    os.environ["PATH"] = os.pathsep.join([str(shims), str(node.parent), os.environ.get("PATH", "")])


# ── 屏幕上的那几行 ────────────────────────────────────────────────────────────


def _say(text: str, mark: str = "◐") -> None:
    print(f"  {mark} {text}", flush=True)


def _clock(secs: float) -> str:
    return f"{int(secs // 60)} 分 {int(secs % 60)} 秒" if secs >= 60 else f"{int(secs)} 秒"


@contextmanager
def _progress() -> Iterator[deps.Progress]:
    """一行,原地更新;不是终端(写进文件的)就半分钟写一行。"""
    live = bool(sys.stdout and sys.stdout.isatty())
    started = time.monotonic()
    last = [started]

    def tell(_secs: float, note: str) -> None:
        now = time.monotonic()
        if not live and now - last[0] < 30:
            return
        last[0] = now
        text = f"已经 {_clock(now - started)} · {note[:48]}"
        if live:  # 用空格盖掉上一行剩下的:老的 Windows 控制台不认清行的控制符
            print(f"\r    {text:<68}", end="", flush=True)
        else:
            _say(text)

    try:
        yield tell
    finally:
        if live:
            print("\r" + " " * 78 + "\r", end="", flush=True)


__all__ = ["NODE", "find_node", "get_ready", "has_node", "install_the_rest", "wanted", "wants_a_window"]


if __name__ == "__main__":
    install_the_rest(sys.argv[1:])
