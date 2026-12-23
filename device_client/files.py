"""和主脑互传文件(主脑那边是 core/file_passing.py)。

``save_file``:从主脑取一个文件存到这台机器的「下载/Galaxy」;``send_file``:把这台机器上的一个文件交给主脑。
收到指令先回「开始了」,在后台线程里传;断了等一会儿从断的地方接着,进程重启后主脑会把没传完的单子再发一遍。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("galaxy-device-client")

CHUNK = 256 * 1024
#: 连着这么多次一个字节都没传成就先停下;重连时主脑会再发一遍
MAX_MISSES = 6

ACTIONS: Dict[str, Dict[str, Any]] = {
    "save_file": {
        "description": "把主脑电脑上的一个文件存到这台电脑的「下载/Galaxy」。参数:path(主脑电脑上的完整路径)",
        "params": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "主脑电脑上的完整路径"}},
            "required": ["path"],
        },
    },
    "send_file": {
        "description": "把这台电脑上的一个文件发到主脑电脑。参数:path(这台电脑上的完整路径)",
        "params": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "这台电脑上的完整路径"}},
            "required": ["path"],
        },
    },
}


class _GiveUp(Exception):
    """再试也没用;原因要告诉主脑。"""


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def _free_name(folder: Path, name: str) -> Path:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[-150:] or "未命名"
    target, n = folder / clean, 1
    while target.exists():
        target = folder / f"{Path(clean).stem} ({n}){Path(clean).suffix}"
        n += 1
    return target


class Files:
    def __init__(
        self,
        state: Dict[str, Any],
        base: Callable[[], str],
        folder: Optional[Path] = None,
        pause_s: float = 2.0,
        locate: Callable[[str], Path] = lambda p: Path(p).expanduser(),
    ) -> None:
        #: 主脑说的路径 → 这台机器上的文件;载体只许在它的工作目录里,出了界抛 ValueError
        self._locate = locate
        self._state, self._base, self._pause_s = state, base, pause_s
        self.folder = folder or Path.home() / "Downloads" / "Galaxy"
        self._busy: Dict[str, threading.Thread] = {}
        self._sent: Dict[str, int] = {}
        #: 收好了、但还没能告诉主脑的(单号 → 存在哪):重试时只补说一声,不重收一遍
        self._saved: Dict[str, str] = {}
        self._lock = threading.Lock()

    def execute(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(params.get("transfer_id") or "")
        if not tid:
            return {"success": False, "error": "没有传输单号(主脑的版本太旧?)"}
        if action == "send_file":
            try:
                path = self._locate(str(params.get("path") or ""))
            except ValueError as exc:
                return {"success": False, "error": str(exc)}
            if not path.is_file():
                return {"success": False, "error": f"这台电脑上没有这个文件:{params.get('path') or '(没给 path)'}"}
            job = (self._send, tid, path)
        else:
            job = (self._fetch, tid, params)
        with self._lock:
            running = self._busy.get(tid)
            if running is None or not running.is_alive():
                self._busy = {k: t for k, t in self._busy.items() if t.is_alive()}
                self._busy[tid] = threading.Thread(target=self._keep_at_it, args=job, daemon=True)
                self._busy[tid].start()
        return {"success": True, "started": True}

    def _keep_at_it(self, once: Callable[[str, Any], None], tid: str, what: Any) -> None:
        misses = 0
        while misses < MAX_MISSES:
            before = self._progress(tid, what)
            try:
                once(tid, what)
                return
            except _GiveUp as exc:
                logger.warning("文件没传成: %s", exc)
                try:
                    self._post_state({"id": tid, "error": str(exc)})
                except (OSError, _GiveUp) as err:
                    logger.warning("没能告诉主脑: %s", err)
                return
            except (OSError, ValueError) as exc:  # 断线、超时、读到一半
                misses = 0 if self._progress(tid, what) > before else misses + 1
                logger.info("传到一半断了,%s 秒后接着: %s", self._pause_s, exc)
                time.sleep(self._pause_s)

    def _progress(self, tid: str, what: Any) -> int:
        part = self._part(tid)
        if isinstance(what, dict):
            return part.stat().st_size if part.exists() else 0
        return self._sent.get(tid, 0)

    def _part(self, tid: str) -> Path:
        return self.folder / f".{re.sub(r'[^A-Za-z0-9_-]', '_', tid)}.part"

    # ── 电脑之间的那条 HTTP ────────────────────────────────────────────────

    def _open(self, method: str, path: str, data: Any = None, headers: Optional[Dict[str, str]] = None, **query: Any):
        url = f"{self._base()}/api/v1/files/{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        head = {"Authorization": f"Bearer {self._state.get('token') or ''}", **(headers or {})}
        req = urllib.request.Request(url, data=data, headers=head, method=method)
        try:
            return urllib.request.urlopen(req, timeout=60)  # noqa: S310 — 配对时存下的主脑地址
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 404, 410):
                raise _GiveUp(
                    {401: "主脑不认这台电脑的令牌", 404: "主脑那边没有这一单了", 410: "主脑上的文件变了"}[exc.code]
                )
            raise

    def _post_state(self, body: Dict[str, Any]) -> Dict[str, Any]:
        with self._open("POST", "transfer/state", json.dumps(body).encode(), {"Content-Type": "application/json"}) as r:
            return json.loads(r.read())

    # ── 收 / 发 ────────────────────────────────────────────────────────────

    def _fetch(self, tid: str, order: Dict[str, Any]) -> None:
        if tid in self._saved:
            self._post_state({"id": tid, "saved_as": self._saved[tid]})
            return
        size = int(order.get("size") or 0)
        self.folder.mkdir(parents=True, exist_ok=True)
        part = self._part(tid)
        if shutil.disk_usage(self.folder).free < size + 200 * 1024 * 1024:
            raise _GiveUp("这台电脑的磁盘不够")
        have = part.stat().st_size if part.exists() else 0
        if have > size:
            part.unlink()
            have = 0
        with open(part, "ab") as out:
            if have < size:
                with self._open("GET", "transfer", id=tid, offset=have) as r:
                    while block := r.read(CHUNK):
                        out.write(block)
        if part.stat().st_size < size:
            raise OSError("没收全")
        if _digest(part) != order.get("sha256"):
            part.unlink()
            raise OSError("收到的和发出的对不上,从头再来")
        target = _free_name(self.folder, str(order.get("name") or ""))
        part.rename(target)
        self._saved[tid] = str(target)
        self._post_state({"id": tid, "saved_as": str(target)})
        logger.info("收到文件: %s", target)

    def _send(self, tid: str, path: Path) -> None:
        size = path.stat().st_size
        with self._open("GET", "transfer/state", id=tid) as r:
            there = json.loads(r.read())
        if there.get("outcome"):
            return  # 上一次其实交到了,只是没听到回执
        have = int(there["received"])
        self._sent[tid] = have
        if have < size:
            with open(path, "rb") as fh:
                fh.seek(have)
                head = {"Content-Length": str(size - have), "Content-Type": "application/octet-stream"}
                with self._open("PUT", "transfer", fh, head, id=tid, offset=have) as r:
                    self._sent[tid] = int(json.loads(r.read())["received"])
        self._post_state({"id": tid, "name": path.name, "sha256": _digest(path)})
        logger.info("文件交给主脑了: %s", path)
