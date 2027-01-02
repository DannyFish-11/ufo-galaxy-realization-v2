"""操作电脑的途中,直接跑一小段 Python:整批改名、搬文件、读写表格、算数,不用一个个点。

脚本在自己的进程里跑,用的是智能体自己那份 Python(装好的库都在,环境里没有密钥),由 ``core.desktop_run_guard`` 看着:
看、算、新建、改名直接做;真要删、要盖掉已有的、要连网、要起别的程序……那一刻停住,从这里去问人(:mod:`core.approval_gate`),
点了头才往下走,没点头那一步就不做。他改口、叫停,脚本连同它起的程序一起停。

做过的改动是看着它的那一边逐条记的,不是脚本自己说的:给模型接着想、给核对的人当依据、没收口再做时不重来一遍。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from core import desktop_run_guard
from core.change_of_mind import Ear
from core.computer_use_planner import StepRecord
from core.config_schema import env_without_secrets
from core.own_process import stop_own_process
from core.proc_text import decode_output

logger = logging.getLogger("Galaxy.DesktopRun")

_GUARD = Path(desktop_run_guard.__file__).resolve()
#: 一点动静都没有(没打印、没碰文件)这么久(秒)就停;模型说了要等更久的照它说的。
_QUIET_S = 60.0
#: 一直有动静也不能没完没了(多半是写成了死循环)。等人点头的时间不算。
_LONGEST_S = 1800.0
#: 打印的给模型看这么多字:开头一点、结尾多一点(报错在结尾)。
_HEAD, _TAIL = 1000, 3000
_KEEP_BYTES = 400_000
#: 一类改动点几个名字
_NAMED = 5

_ASKS = {
    "delete": "删除「{place}」里的文件,先从「{what}」开始",
    "delete_all": "删掉整个文件夹「{what}」",
    "change": "改掉「{place}」里已经有的文件,先从「{what}」开始",
    "private": "看「{what}」,那里多半是密钥、登录信息或程序自己的数据",
    "private_write": "往「{place}」里写,那里多半是密钥、登录信息或程序自己的数据(「{what}」)",
    "make": "新建或者搬动文件,先从「{what}」开始",
    "net": "连到 {what}",
    "launch": "起别的程序:{what}(它接着做什么就看不住了)",
    "registry": "改注册表:{what}",
    "system": "直接调用系统函数({what}),之后它碰什么就看不住了",
    "library": "用「{what}」这个库,它绕过 Python 直接碰文件和程序,之后看不住",
    "unknown": "做一件认不出来的事({what})",
}
_DID = (("make", "新建"), ("move", "改名或搬走"), ("change", "改了"), ("delete", "删了"))


def _private_names() -> List[str]:
    from core.node_action_risk import _PRIVATE_DIRS

    return sorted(_PRIVATE_DIRS)


def _our_places() -> List[str]:
    """智能体自己的程序和数据:密钥、记忆、设置都在里面。"""
    from core.data_paths import data_path

    return [str(Path(__file__).resolve().parent.parent), os.path.abspath(data_path())]


def _its_own_python() -> List[str]:
    """Python 自己和装好的库在哪:看它们不算碰私人的东西(装在用户目录里的 Python,整个都在 AppData 底下)。"""
    places = [sys.prefix, sys.base_prefix, *sysconfig.get_paths().values()]
    places += [p for p in sys.path if "site-packages" in p]
    return sorted({os.path.realpath(p) for p in places})


class ScriptRun:
    """跑一段。:meth:`go` 被取消时连同它起的程序一起停;停下之前做过什么仍在 :attr:`did`。"""

    def __init__(self, script: str, why: str = "", quiet_s: Any = None) -> None:
        self.script, self.why = script, why
        try:
            self._quiet = max(_QUIET_S, min(float(quiet_s), _LONGEST_S))
        except (TypeError, ValueError):
            self._quiet = _QUIET_S
        self.ok, self.error = False, ""
        self._raw = bytearray()
        self._changes: Dict[str, Dict[str, str]] = {verb: {} for verb, _ in _DID}
        self._refused: List[str] = []
        self._asked = 0.0
        self._id = hashlib.sha256(script.encode()).hexdigest()[:12]

    # ── 结果 ────────────────────────────────────────────────────────────────
    @property
    def printed(self) -> str:
        text = decode_output(bytes(self._raw))[0].replace("\r\n", "\n").strip()
        return text if len(text) <= _HEAD + _TAIL else f"{text[:_HEAD]}\n……(中间省了)……\n{text[-_TAIL:]}"

    @property
    def did(self) -> List[str]:
        """真的改了什么,每类一句。看着它的那一边是在动手前记的,动手没成的(盘满、没权限)这里对一遍再算。"""
        said = []
        for verb, word in _DID:
            there = verb != "delete"
            done = {p: to for p, to in self._changes[verb].items() if os.path.lexists(to or p) == there}
            if not done:
                continue
            names = [f"{Path(p).name} → {to}" if to else p for p, to in list(done.items())[:_NAMED]]
            said.append(f"{word} {len(done)} 个:{';'.join(names)}{' 等' if len(done) > _NAMED else ''}")
        return said

    # ── 跑 ──────────────────────────────────────────────────────────────────
    async def go(self) -> None:
        from core.node_action_risk import MODERATE, current_dial, needs_human

        loop, heard = asyncio.get_running_loop(), asyncio.Queue()  # type: ignore[var-annotated]

        def put(message: Any) -> None:
            with contextlib.suppress(RuntimeError):  # 循环已经收了
                loop.call_soon_threadsafe(heard.put_nowait, message)

        temp = os.path.realpath(tempfile.mkdtemp(prefix="galaxy_run_"))
        proc = await asyncio.to_thread(self._start, temp)
        given = {
            "script": self.script,
            "path": [p for p in sys.path if "site-packages" in p],
            "private": _private_names(),
            "ours": _our_places(),
            "lib": _its_own_python(),
            "temp": temp,
            "careful": needs_human(MODERATE, current_dial()),
        }
        talker = threading.Thread(target=self._listen, args=(proc, put), daemon=True)
        printer = threading.Thread(target=self._collect, args=(proc, put), daemon=True)
        threading.Thread(target=lambda: put(proc.wait()), daemon=True).start()
        talker.start(), printer.start()
        began = time.monotonic()
        try:
            self._answer(proc, given)
            while True:
                try:
                    message = await asyncio.wait_for(heard.get(), self._quiet)
                except asyncio.TimeoutError:
                    self.error = f"{self._quiet:.0f} 秒没有一点动静,停下了;真要等这么久就写上 seconds"
                    return
                if isinstance(message, int):
                    break
                await self._take(proc, message)
                if time.monotonic() - began - self._asked > _LONGEST_S:
                    self.error = f"跑了 {_LONGEST_S / 60:.0f} 分钟还没完,停下了"
                    return
            # 它起的程序可能还握着这两路不放:最多再等一小会儿
            await asyncio.to_thread(lambda: (talker.join(1.0), printer.join(1.0)))
            await asyncio.sleep(0)
            while not heard.empty():
                left = heard.get_nowait()
                if isinstance(left, dict) and "did" in left:
                    await self._take(proc, left)
            self.ok = message == 0
            if not self.ok:
                self.error = (self.printed.splitlines() or [f"退出码 {message}"])[-1]
        finally:
            await asyncio.shield(asyncio.to_thread(self._clean_up, proc, temp))

    def _start(self, temp: str) -> "subprocess.Popen[bytes]":
        hidden = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}  # type: ignore
        return subprocess.Popen(  # noqa: S603 — 参数都是自己的;脚本从标准输入给
            [sys.executable, "-I", "-B", "-u", "-X", "utf8", str(_GUARD)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(Path.home()),
            env={**env_without_secrets(), "TMPDIR": temp, "TEMP": temp, "TMP": temp},
            start_new_session=sys.platform != "win32",
            **hidden,
        )

    @staticmethod
    def _clean_up(proc: "subprocess.Popen[bytes]", temp: str) -> None:
        stop_own_process(proc)
        with contextlib.suppress(OSError):
            proc.stdin.close()  # type: ignore[union-attr]
        shutil.rmtree(temp, ignore_errors=True)

    def _collect(self, proc: "subprocess.Popen[bytes]", put: Any) -> None:
        with contextlib.suppress(OSError, ValueError):
            while chunk := proc.stdout.read1(65536):  # type: ignore[union-attr]
                self._raw += chunk
                if len(self._raw) > _KEEP_BYTES:
                    self._raw[_KEEP_BYTES // 4 : -_KEEP_BYTES // 2] = b"\n...\n"
                put({})

    @staticmethod
    def _listen(proc: "subprocess.Popen[bytes]", put: Any) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in proc.stderr:  # type: ignore[union-attr]
                with contextlib.suppress(ValueError):
                    message = json.loads(line)
                    if isinstance(message, dict):
                        put(message)

    @staticmethod
    def _answer(proc: "subprocess.Popen[bytes]", message: Dict[str, Any]) -> None:
        with contextlib.suppress(OSError, ValueError):  # 它已经退了
            proc.stdin.write((json.dumps(message) + "\n").encode())  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]

    async def _take(self, proc: "subprocess.Popen[bytes]", message: Dict[str, Any]) -> None:
        if message.get("did") in self._changes:
            path, to = str(message.get("path")), str(message.get("to") or "")
            moved = self._changes["move"]
            if to:  # 先改成临时名、再改成最后的名字:只说从哪到哪
                path = next((first for first, now in moved.items() if now == path), path)
            self._changes[message["did"]][path] = to
            if path == to:
                del moved[path]
        elif message.get("ask"):
            at = time.monotonic()
            why = await self._may(str(message["ask"]), str(message.get("place")), str(message.get("what")))
            self._asked += time.monotonic() - at
            self._answer(proc, {"why": why})

    async def _may(self, kind: str, place: str, what: str) -> str:
        """问人。返回不行的原因;空串 = 点头了。点一次头管这段脚本里同一类、同一处的。"""
        from core.approval_gate import request_approval

        wants = _ASKS.get(kind, _ASKS["unknown"]).format(place=place, what=what[:300])
        asked = await request_approval(
            key=f"desktop:run:{self._id}:{kind}",
            target=place,
            what=f"操作电脑时跑的脚本{f'({self.why})' if self.why else ''}要{wants}",
            risk="high",
        )
        if asked.approved:
            return ""
        self._refused.append(wants)
        return f"他没点头,没有做:{wants}({asked.reason})"

    @property
    def refused(self) -> List[str]:
        return [f"他没点头,没有做:{wants}" for wants in self._refused]

    def result(self) -> str:
        """给模型看的:打印了什么、真的改了什么、哪些没点头。"""
        parts = [f"打印的:\n{self.printed}"] if self.printed else []
        if self.did:
            parts.append("实际的改动(系统记的):" + "。".join(self.did))
        if self._refused:
            parts.append("。".join(self.refused) + "。别换个办法去做")
        return "\n".join(parts)


async def run_as_step(rec: StepRecord, ear: Optional[Ear] = None) -> None:
    """操作电脑的循环里「跑一段脚本」这一步。结果写回 ``rec``。"""
    from core.action_journal import OUTCOME_FAILED, journaled

    script = str(rec.params.get("script") or "").strip()
    if not script:
        rec.error = "没写脚本"
        return
    run = ScriptRun(script, rec.reason, rec.params.get("seconds"))
    rec.dispatched = True
    with journaled("computer_use", "run", rec.params) as entry:
        going = asyncio.ensure_future(run.go())
        try:
            with contextlib.suppress(Exception):  # 怎么没跑起来的,下面说
                await (ear or Ear()).unless_changed(going)
        finally:
            going.cancel()
            await asyncio.wait({going})  # 停干净了再往下走
        if going.cancelled():
            run.error = "他改口了,跑到一半停下了"
        elif going.exception() is not None:
            run.error = f"没跑起来:{going.exception()}"
        rec.success, rec.error = run.ok, run.error
        rec.got, rec.did = run.result(), run.did + run.refused
        if not run.ok:
            entry.outcome, entry.error = OUTCOME_FAILED, run.error


__all__ = ["ScriptRun", "run_as_step"]
