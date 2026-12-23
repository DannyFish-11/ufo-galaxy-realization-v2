"""电脑和设备互传文件。

智能体照常用 ``devices__invoke``:设备声明了 ``save_file``(把电脑上的文件存到设备上)/ ``send_file``(把设备上的
文件发到电脑)就能传;这里只在下发前后多做一步 —— 开一张传输单,等文件真的到了再说做成了。设备自己也能发起
(手机上「分享 → Galaxy」)。

文件本身走 HTTP(core/routes/files.py),不挤占收发指令的那条连接。**断了接着传**:收的一方已经有多少字节,就从
哪里往下要;设备重连时没传完的单子自动重新下发(:func:`resume`),后端重启也一样(单子存盘)。收完核对大小和
SHA-256,对上了才改成正式的名字。发到电脑的放「下载/Galaxy」,重名的加序号,不覆盖。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

logger = logging.getLogger("Galaxy.FilePassing")

SAVE, SEND = "save_file", "send_file"
#: 这么久一个字节都没动,就不让智能体干等了;传完再告诉你
STALL_S = 20.0
#: 一直在传也最多陪着等这么久:设备那边一次只做一件事,大文件不能一直占着
WAIT_S = 60.0
KEEP_S = 24 * 3600.0
CHUNK = 256 * 1024


class TransferRefused(Exception):
    """这一次不收,原因是说给人听的。"""


@dataclass
class Transfer:
    id: str
    device_id: str
    to_device: bool
    created_at: float
    path: str = ""
    name: str = ""
    size: int = 0
    sha256: str = ""
    #: 当初发给设备的参数,重新下发时用;None = 设备自己发起的,它自己会接着传
    params: Optional[Dict[str, Any]] = None
    saved_as: str = ""
    #: 空 = 还在传;"done" / "failed"
    outcome: str = ""
    why: str = ""
    #: 没人在等结果了,传完要主动说一声
    tell: bool = False


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def inbox() -> Path:
    from core.data_paths import data_path

    downloads = Path.home() / "Downloads"
    return downloads / "Galaxy" if downloads.is_dir() else Path(data_path("received"))


def _free_name(folder: Path, name: str) -> Path:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[-150:] or "未命名"
    target, n = folder / clean, 1
    while target.exists():
        target = folder / f"{Path(clean).stem} ({n}){Path(clean).suffix}"
        n += 1
    return target


class FilePassing:
    def __init__(self) -> None:
        from core.data_paths import data_path

        self._book = Path(data_path("file_transfers.json"))
        self._parts = Path(data_path("incoming"))
        self._all: Dict[str, Transfer] = {}
        self._moved: Dict[str, float] = {}
        self._changed: Dict[str, asyncio.Event] = {}
        try:
            rows = json.loads(self._book.read_text(encoding="utf-8"))["transfers"]
            self._all = {r["id"]: Transfer(**r) for r in rows if r["created_at"] > time.time() - KEEP_S}
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("没传完的单子读不出来: %s", exc)

    # ── 单子 ──────────────────────────────────────────────────────────────

    def _save(self) -> None:
        from core.atomic_json import atomic_write_json

        old = time.time() - KEEP_S
        for t in [t for t in self._all.values() if t.created_at < old]:
            self.drop(t.id)
        atomic_write_json(str(self._book), {"transfers": [asdict(t) for t in self._all.values()]})

    def open(self, device_id: str, *, to_device: bool, **about: Any) -> Transfer:
        t = Transfer(secrets.token_urlsafe(16), device_id, to_device, time.time(), **about)
        self._all[t.id] = t
        self._save()
        return t

    def get(self, transfer_id: str) -> Optional[Transfer]:
        return self._all.get(transfer_id)

    def drop(self, transfer_id: str) -> None:
        self._all.pop(transfer_id, None)
        self._moved.pop(transfer_id, None)
        self._changed.pop(transfer_id, None)
        self._part(transfer_id).unlink(missing_ok=True)

    def unfinished(self, device_id: str) -> list:
        return [t for t in self._all.values() if t.device_id == device_id and not t.outcome]

    def _part(self, transfer_id: str) -> Path:
        return self._parts / f"{transfer_id}.part"

    # ── 传 ────────────────────────────────────────────────────────────────

    def moving(self, t: Transfer) -> bool:
        return time.monotonic() - self._moved.get(t.id, float("-inf")) < STALL_S

    def _touch(self, t: Transfer) -> None:
        self._moved[t.id] = time.monotonic()

    def received(self, t: Transfer) -> int:
        try:
            return self._part(t.id).stat().st_size
        except FileNotFoundError:
            return 0

    async def read(self, t: Transfer, offset: int):
        """从 ``offset`` 往下读要发给设备的那个文件。"""
        with open(t.path, "rb") as fh:
            fh.seek(offset)
            while block := await asyncio.to_thread(fh.read, CHUNK):
                self._touch(t)
                yield block

    async def write(self, t: Transfer, offset: int, blocks: Any) -> int:
        """接着 ``offset`` 往下收。返回一共收到多少;中途断了,收到的照样留着。"""
        if t.outcome or offset != self.received(t):
            raise TransferRefused("接不上:要从已经收到的地方往下传")
        self._parts.mkdir(parents=True, exist_ok=True)
        with open(self._part(t.id), "ab") as fh:
            async for block in blocks:
                if shutil.disk_usage(self._parts).free < len(block) + 200 * 1024 * 1024:
                    raise TransferRefused("电脑上的磁盘快满了")
                await asyncio.to_thread(fh.write, block)
                self._touch(t)
        return self.received(t)

    async def finish(
        self, t: Transfer, *, name: str = "", sha256: str = "", saved_as: str = "", error: str = ""
    ) -> None:
        """设备说这一单完了。设备发来的在这里核对、改成正式的名字。"""
        if t.outcome:
            return  # 它没收到上一次的回执,又说了一遍
        if error:
            t.outcome, t.why = "failed", error[:300]
        elif t.to_device:
            t.outcome, t.saved_as = "done", saved_as or t.name
        else:
            part = self._part(t.id)
            if not part.exists() and sha256 == hashlib.sha256().hexdigest():
                self._parts.mkdir(parents=True, exist_ok=True)
                part.touch()  # 空文件:一个字节都没传
            if not part.exists() or await asyncio.to_thread(_digest, part) != sha256:
                part.unlink(missing_ok=True)
                raise TransferRefused("收到的和发出的对不上,要从头再传一次")
            folder = inbox()
            folder.mkdir(parents=True, exist_ok=True)
            target = _free_name(folder, name or t.name)
            await asyncio.to_thread(shutil.move, str(part), str(target))
            t.outcome, t.name, t.saved_as, t.size = "done", target.name, str(target), target.stat().st_size
        self._save()
        self._changed.setdefault(t.id, asyncio.Event()).set()
        if t.tell:
            await self._say(t)

    async def settle(self, t: Transfer) -> bool:
        """等它传完。停住了、或等太久了返回 False。"""
        give_up = time.monotonic() + WAIT_S
        done = self._changed.setdefault(t.id, asyncio.Event())
        self._touch(t)
        while not t.outcome and self.moving(t) and time.monotonic() < give_up:
            try:
                await asyncio.wait_for(done.wait(), 1.0)
            except asyncio.TimeoutError:
                continue
        return bool(t.outcome)

    async def _say(self, t: Transfer) -> None:
        from core.device_boundaries import _name
        from core.speaking_up import tell_person

        who = f"「{_name(t.device_id)}」"
        if t.outcome == "failed":
            text = f"和{who}传「{t.name or '文件'}」没成:{t.why}"
        elif t.to_device:
            text = f"「{t.name}」已经传到{who}上了:{t.saved_as}"
        else:
            text = f"{who}发来的「{t.name}」收到了,在 {t.saved_as}"
        await tell_person(text, source="file_passing", device_id=t.device_id if t.to_device else "")


# ── 下发 ─────────────────────────────────────────────────────────────────────────

Send = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]


def _order(t: Transfer) -> Dict[str, Any]:
    """发给设备的那份参数:哪张单子、多大、怎么核对。电脑上的路径不告诉设备。"""
    if t.to_device:
        return {"transfer_id": t.id, "name": t.name, "size": t.size, "sha256": t.sha256}
    return {**(t.params or {}), "transfer_id": t.id}


def _report(t: Transfer) -> Dict[str, Any]:
    if t.outcome == "failed":
        return {"success": False, "error": t.why}
    return {"success": True, "name": t.name, "saved_as": t.saved_as, "bytes": t.size}


async def invoke(device_id: str, action: str, params: Dict[str, Any], send: Send) -> Dict[str, Any]:
    """``devices__invoke`` 的 ``save_file`` / ``send_file``。``send``:把一条动作发给设备。"""
    passing = get_file_passing()
    if action == SAVE:
        path = Path(str(params.get("path") or "")).expanduser()
        if not params.get("path") or not path.is_file():
            return {"success": False, "error": f"电脑上没有这个文件:{params.get('path') or '(没给 path)'}"}
        about = {
            "path": str(path.resolve()),
            "name": path.name,
            "size": path.stat().st_size,
            "sha256": await asyncio.to_thread(_digest, path),
        }
    else:
        about = {}
    t = passing.open(device_id, to_device=action == SAVE, params=params, **about)
    r = await send(_order(t))
    if not r.get("success"):
        passing.drop(t.id)
        return r
    answer = r.get("result") if isinstance(r.get("result"), dict) else r
    if answer.get("waiting_for_person"):
        t.tell = True
        passing._save()
        return r
    if await passing.settle(t):
        return _report(t)
    t.tell = True
    passing._save()
    how = "还在传" if passing.moving(t) else "设备那边此刻没动静,它连回来会从断的地方接着传"
    note = f"还没传完,{how}。传完会主动告诉用户 —— 不用再传一次"
    return {"success": True, "finished": False, "note": note}


async def _again(t: Transfer) -> None:
    from core.unified.connection_manager import get_unified_connection_manager

    action = SAVE if t.to_device else SEND
    raw = await get_unified_connection_manager().send_command_and_wait(t.device_id, action, _order(t), timeout=30.0)
    logger.info("「%s」没传完,重新下发给 %s: %s", t.name or t.id, t.device_id, (raw or {}).get("error") or "ok")


def resume(device_id: str) -> None:
    """设备(重新)报完能力了:没传完的单子再发一次,它从断的地方接着传。"""
    passing = get_file_passing()
    for t in passing.unfinished(device_id):
        if t.to_device and not os.path.isfile(t.path):
            passing.drop(t.id)
        elif t.params is not None and not passing.moving(t):
            t.tell = True
            task = asyncio.get_running_loop().create_task(_again(t))
            _tasks.add(task)
            task.add_done_callback(_tasks.discard)


_tasks: set = set()
_passing: Optional[FilePassing] = None


def get_file_passing() -> FilePassing:
    global _passing
    if _passing is None:
        _passing = FilePassing()
    return _passing


def reset_file_passing() -> None:
    """测试用。"""
    global _passing
    _passing = None
