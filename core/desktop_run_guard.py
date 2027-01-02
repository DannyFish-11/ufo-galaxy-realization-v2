"""操作电脑时跑的那段脚本,在它自己的进程里由这个文件看着(``core.desktop_run`` 拉起来,不单独用)。

Python 每次要删文件、写文件、起程序、连网,都会先报一声(PEP 578 的审计事件)。这里就在**真要动手的那一刻**拦住看:

* 看、算、新建、改名、搬走:直接做,做了什么记下来;
* 收不回来的(删、盖掉已有的、碰放密钥的地方、连网、起别的程序、改注册表……)和认不出来的:停住,问那一边,点了头才往下走;
* 这段脚本自己建的东西,它随便改、随便删。

挡的是写错、想岔,不是隔离墙:点头让它起的程序、点头让它用的那些绕过 Python 的库,之后做什么这里看不见;
lxml 直接往路径里写文件也看不见(openpyxl、python-docx 不走那条)。

只用标准库,不 import 本仓别的东西:它得起得快,也不该把密钥带进脚本的进程。
"""

import builtins
import json
import linecache
import os
import sys
import threading
import time
import traceback
import types

NAME = "<脚本>"

#: 只看、只算,或者做的事下面一层还会再报一次的
_FINE = frozenset(
    """compile exec code.__new__ function.__new__ array.__new__ mmap.__new__ marshal.loads marshal.load marshal.dumps
    pickle.find_class object.__getattr__ object.__setattr__ object.__delattr__ builtins.id builtins.input
    builtins.input/result sys._getframe sys._getframemodulename sys._current_frames sys._current_exceptions
    sys.addaudithook sys.excepthook sys.unraisablehook sys.setprofile sys.settrace sys.set_asyncgen_hooks_firstiter
    sys.set_asyncgen_hooks_finalizer os.listdir os.scandir os.walk os.fwalk os.getxattr os.listxattr os.chdir
    os.fchdir os.putenv os.unsetenv os.lockf os.add_dll_directory os.listdrives os.listvolumes os.listmounts
    glob.glob glob.glob/2 pathlib.Path.glob pathlib.Path.rglob tempfile.mkstemp tempfile.mkdtemp shutil.copyfile
    shutil.copymode shutil.copystat shutil.copytree shutil.move shutil.make_archive shutil.unpack_archive
    shutil.chown time.sleep socket.__new__ socket.gethostname socket.getservbyname socket.getservbyport
    sqlite3.connect/handle ctypes.addressof ctypes.get_errno ctypes.get_last_error ctypes.set_errno
    ctypes.set_last_error urllib.Request winreg.OpenKey winreg.OpenKey/result winreg.EnumKey winreg.EnumValue
    winreg.QueryInfoKey winreg.QueryValue winreg.QueryReflectionKey winreg.ExpandEnvironmentStrings
    winreg.PyHKEY.Detach _winapi.CreatePipe _wmi.exec_query""".split()
)
_FINE_FAMILIES = ("cpython.", "_thread.", "fcntl.", "msvcrt.", "gc.", "http.client.", "smtplib.", "ftplib.", "imaplib.")
_LAUNCH = ("subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile", "os.startfile/2",
           "pty.spawn", "webbrowser.open", "_winapi.CreateProcess")  # fmt: skip
_TOUCH = {"os.chmod": 2, "os.chown": 3, "os.utime": 3, "os.chflags": 99, "os.setxattr": 99, "os.removexattr": 99}
_TOUCH["os.truncate"] = 99
#: 带编译部分、但碰文件都老老实实经过 Python 的库
_HONEST = frozenset({"numpy", "pandas", "PIL", "lxml", "charset_normalizer", "yaml", "_yaml", "markupsafe"})
_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

DELETE, DELETE_ALL, CHANGE, MAKE = "delete", "delete_all", "change", "make"
PRIVATE, PRIVATE_WRITE = "private", "private_write"
NET, LAUNCH, REGISTRY, SYSTEM, LIBRARY, UNKNOWN = "net", "launch", "registry", "system", "library", "unknown"


def _text(value):
    return os.fsdecode(value) if isinstance(value, (bytes, os.PathLike)) else str(value)


def _under(path, folder):
    path, folder = os.path.normcase(path), os.path.normcase(folder).rstrip("\\/")
    return path == folder or path.startswith(folder + os.sep) or path.startswith(folder + "/")


class Guard:
    """``ask(kind, place, what) -> 为什么不行(空 = 可以)``;``tell(message)`` 报一件做了的事。"""

    def __init__(self, ask, tell, *, private, ours=(), lib=(), temp="", careful=False):
        self._ask, self._tell, self._private_names = ask, tell, frozenset(private)
        self._ours, self._lib, self._temp, self._careful = tuple(ours), tuple(lib), temp, careful
        self._made, self._yes, self._no = set(), set(), {}
        self._lock, self._mine, self._beat = threading.RLock(), threading.local(), 0.0

    # ── 这是哪儿 ────────────────────────────────────────────────────────────
    def _where(self, path, fd=-1, follow=False):
        path = _text(path)
        if fd not in (-1, None) and not os.path.isabs(path):
            try:
                path = os.path.join(os.readlink(f"/proc/self/fd/{fd}"), path)
            except OSError:
                return os.path.join("(不知道在哪)", path)
        if follow:
            return os.path.realpath(path)
        folder, name = os.path.split(os.path.abspath(path))
        return os.path.join(os.path.realpath(folder), name)

    def _own(self, path):
        """脚本自己建的,或者在给它的临时目录里。"""
        return (self._temp and _under(path, self._temp)) or any(path == m or _under(path, m) for m in self._made)

    def _private(self, path):
        parts = path.replace("\\", "/").split("/")
        return any((p.startswith(".") and p.strip(".")) or p.lower() in self._private_names for p in parts) or any(
            _under(path, r) for r in self._ours
        )

    # ── 问 ──────────────────────────────────────────────────────────────────
    def _need(self, kind, place, what):
        if (kind, place) in self._yes:
            return
        why = self._no.get((kind, place))
        if why is None:
            why = self._ask(kind, place, what)
            if why:
                self._no[(kind, place)] = why
            else:
                self._yes.add((kind, place))
        if why:
            raise PermissionError(why)

    def _did(self, verb, path, to=""):
        if not (self._temp and _under(to or path, self._temp)):
            self._tell({"did": verb, "path": path, "to": to})

    def _change(self, path, new):
        """要往 ``path`` 里写。"""
        if self._own(path):
            return
        if self._private(path):
            self._need(PRIVATE_WRITE, os.path.dirname(path), path)
        if new:
            self._need(MAKE, "", path) if self._careful else None
            self._made.add(path)
            self._did("make", path)
        else:
            self._need(CHANGE, os.path.dirname(path), path)
            self._did("change", path)

    def _delete(self, path):
        if self._own(path) or any(k == DELETE_ALL and _under(path, p) for k, p in self._yes):
            return
        self._need(DELETE, os.path.dirname(path), path)
        self._did("delete", path)

    # ── 每一声 ──────────────────────────────────────────────────────────────
    def __call__(self, event, args):
        if getattr(self._mine, "busy", False) or event in _FINE or event.startswith(_FINE_FAMILIES):
            if event != "time.sleep":
                self._alive()
            return
        with self._lock:
            self._mine.busy = True
            try:
                self._look(event, args)
            finally:
                self._mine.busy = False
        self._alive()

    def rest(self):
        """脚本已经完了,往后是这个文件自己在收尾。"""
        self._mine.busy = True

    def _alive(self):
        now = time.monotonic()
        if now - self._beat > 1 and not getattr(self._mine, "busy", False):
            self._beat = now
            self._tell({})

    def _look(self, event, a):
        if event == "open":
            self._open(*a[:3])
        elif event == "_winapi.CopyFile2":  # Windows 上 shutil.copy2 走这个,不经过 open
            self._open(a[0], "r", 0)
            self._open(a[1], "w", 0)
        elif event == "import":
            self._import(str(a[0]), a[1])
        elif event in ("os.remove", "os.rmdir"):
            self._delete(self._where(a[0], a[1] if len(a) > 1 else -1))
        elif event == "shutil.rmtree":
            path = self._where(a[0], a[1] if len(a) > 1 else -1)
            if not self._own(path):
                self._need(DELETE_ALL, path, path)
                self._did("delete", path)
        elif event == "os.rename":
            self._rename(self._where(a[0], a[2]), self._where(a[1], a[3]))
        elif event == "os.mkdir":
            path = self._where(a[0], a[2] if len(a) > 2 else -1)
            if not os.path.exists(path):
                self._change(path, True)
        elif event in _TOUCH:
            path, at = a[0], _TOUCH[event]
            if not isinstance(path, int) and not self._own(self._where(path, a[at] if len(a) > at else -1)):
                self._change(self._where(path, a[at] if len(a) > at else -1), False)
        elif event == "sqlite3.connect":
            path = _text(a[0])
            if path not in ("", ":memory:"):
                path = self._where(path.removeprefix("file:").split("?")[0], follow=True)
                self._change(path, not os.path.exists(path))
        elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
            self._connect(_text(a[0]))
        elif event in ("socket.connect", "socket.sendto", "socket.sendmsg", "socket.bind"):
            at = a[1]
            self._connect(_text(at[0]) if isinstance(at, tuple) and at else _text(at))
        elif event in _LAUNCH:
            self._launch(event, a)
        elif event.startswith("winreg."):
            self._need(REGISTRY, str(a[0]), " ".join(str(x) for x in a[:3]))
        elif event == "ctypes.dlopen":
            path = _text(a[0]) if a[0] else ""
            if os.path.dirname(path) and not any(_under(path, r) for r in self._lib):
                self._need(SYSTEM, "", path)
        elif event.startswith("ctypes."):
            name = str(a[1]) if event == "ctypes.dlsym" else event
            if name not in ("GetLastError", "FormatError"):  # ctypes 自己一载进来就要用的
                self._need(SYSTEM, "", name)
        else:
            self._need(UNKNOWN, event, f"{event} {a}"[:200])

    def _open(self, path, mode, flags):
        if isinstance(path, int):
            return
        flags = flags if isinstance(flags, int) else 0
        writing = any(c in mode for c in "wax+") if isinstance(mode, str) else bool(flags & _WRITES)
        path = self._where(path, follow=True)
        if path == os.path.realpath(os.devnull) or path.lower().endswith(("\\nul", "\\con", "\\conout$", "\\conin$")):
            return
        if writing:
            self._change(path, not os.path.exists(path))
        elif not self._own(path) and self._private(path) and not any(_under(path, r) for r in self._lib):
            self._need(PRIVATE, os.path.dirname(path), path)

    def _rename(self, src, dst):
        if os.path.lexists(dst) and not (os.path.exists(src) and os.path.exists(dst) and os.path.samefile(src, dst)):
            if not self._own(dst):
                self._need(CHANGE, os.path.dirname(dst), dst)
        if self._own(src):
            self._made = {dst + m[len(src) :] if _under(m, src) else m for m in self._made} | {dst}
            self._did("make", dst)
            return
        for path in (src, dst):
            if self._private(path) and not self._own(path):
                self._need(PRIVATE_WRITE, os.path.dirname(path), path)
        if self._careful:
            self._need(MAKE, "", dst)
        self._did("move", src, dst)

    def _import(self, name, file):
        top = name.split(".")[0]
        if file and top not in _HONEST and "site-packages" in str(file).replace("\\", "/").split("/"):
            self._need(LIBRARY, top, top)

    def _connect(self, host):
        if (NET, host) in self._yes:
            return
        self._need(NET, host, host)
        try:  # 点头的是这个名字,接着连的是它解出来的地址
            import socket

            self._yes.update((NET, str(info[4][0])) for info in socket.getaddrinfo(host, None))
        except Exception:  # noqa: BLE001 — 解不出来:脚本自己会碰到同样的错
            pass

    def _launch(self, event, a):
        if event in ("_winapi.CreateProcess", "os.posix_spawn") and getattr(self._mine, "launching", False):
            self._mine.launching = False  # 刚点过头的那一个,系统这一层再报一次
            return
        said = a[1] if event in ("subprocess.Popen", "_winapi.CreateProcess") and len(a) > 1 else a[0]
        if isinstance(said, (list, tuple)):
            said = " ".join(_text(x) for x in said)
        self._need(LAUNCH, _text(said), _text(said))
        self._mine.launching = event == "subprocess.Popen"


def main():
    talk, heard = os.fdopen(os.dup(2), "w", encoding="utf-8"), os.fdopen(os.dup(0), "r", encoding="utf-8")
    os.dup2(1, 2)  # 脚本打印的、报错的是一路;跟那一边说话是另一路
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    given = json.loads(heard.readline())
    sys.path.extend(p for p in given["path"] if p not in sys.path)
    speaking = threading.Lock()

    def tell(message):
        with speaking:
            talk.write(json.dumps(message, ensure_ascii=False) + "\n")
            talk.flush()

    def ask(kind, place, what):
        tell({"ask": kind, "place": place, "what": what})
        answer = heard.readline()
        return json.loads(answer)["why"] if answer else "没有人能回答"

    script = types.ModuleType("__main__")
    linecache.cache[NAME] = (len(given["script"]), None, given["script"].splitlines(True), NAME)
    guard = Guard(ask, tell, private=given["private"], ours=given["ours"], lib=given["lib"],
                  temp=given["temp"], careful=given["careful"])  # fmt: skip
    sys.modules["__main__"] = script
    sys.argv = [NAME]
    sys.addaudithook(guard)
    try:
        builtins.exec(compile(given["script"], NAME, "exec"), script.__dict__)
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 — 报错原样给那一边看,只去掉这个文件自己那几行
        guard.rest()
        said = seen = traceback.TracebackException.from_exception(exc)
        while seen is not None:
            seen.stack = traceback.StackSummary.from_list([f for f in seen.stack if f.filename != __file__])
            seen = seen.__cause__ or seen.__context__
        print("".join(said.format()), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
