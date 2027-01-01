"""做到一半断了(后端崩了、电脑断电),回来接着做。

一件事开始时记一笔(原话、从哪儿发起),每调一次工具再记一笔(开始做、做成没有),做完就划掉
(``$GALAXY_DATA_DIR/unfinished.json``)。正常结束、出错、被你叫停都会划掉 —— 所以启动时还在上面的,就是真断在
半路的。:func:`pick_up` 把它们接着做:原话加上「已经做过哪几步」交还给智能体,让它先看实际做到哪了再往下做,
做完在当初发起的那台设备上告诉你。

不闷头做的两种:

* 断了超过 :data:`STILL_FRESH_S` 的(昨晚的「把灯打开」今早不该突然执行)—— 只告诉你,你说接着做它才做;
* 接着做的时候又断了的 —— 很可能就是它弄崩的,不再自动试。

自发注意力、主动感知这类没人要的不记。写盘在单独一条线程里按顺序做,不占说话的时间。
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional, Set

logger = logging.getLogger("Galaxy.CarryOn")

SOURCE = "carry_on"
STILL_FRESH_S = 3600.0
#: 等面板 / 发起的那台设备连回来,最多这么久 —— 接着做时可能要你点头
WAIT_FOR_PERSON_S = 60.0
_FILE = "unfinished.json"
_MAX_STEPS = 40
_ARGS_CHARS = 200
_ACCOUNT_CHARS = 2000
_AGAIN = "交代的这件事做到一半断了(后台重启过),现在接着做]\n"
_NOT_KEPT = frozenset({"e2e", "test"})

DOING, DONE, FAILED = "不知道做没做完", "做成了", "没做成"

_current: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("galaxy_unfinished", default=None)


def _tell_panel() -> None:
    from core.lumiv_websocket_bridge import panel_feed_changed

    panel_feed_changed()


class Unfinished:
    """此刻在做的事。``left``:上一个进程留下的、断在半路的那些。"""

    def __init__(self) -> None:
        from core.data_paths import data_path

        self._path = data_path(_FILE)
        self._lock = threading.Lock()
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="unfinished")
        self._now: Dict[str, Dict[str, Any]] = {}
        self._seen: Dict[str, Any] = {}  # 随话发来的图 / 声音:只放内存,不写盘
        self._asking: List[str] = []  # 停下来等你的那几件:只放内存,重启后没有人在等
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                self.left: List[Dict[str, Any]] = [e for e in json.load(fh)["items"] if e.get("message")]
        except FileNotFoundError:
            self.left = []
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning("没做完的事读不出来(%s): %s", self._path, exc)
            self.left = []

    def _save(self) -> None:
        # 断在半路的在接手之前也照留着:还没来得及接手又断了,不能把它丢了
        text = json.dumps({"items": [*self.left, *self._now.values()]}, ensure_ascii=False)
        self._writer.submit(self._write, text)

    def _write(self, text: str) -> None:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self._path)), exist_ok=True)
            tmp = f"{self._path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.debug("没做完的事没写进盘: %s", exc)

    def add(self, entry: Dict[str, Any], seen: Any = None) -> str:
        with self._lock:
            if seen is not None:
                self._seen[entry["id"]] = seen
            self._now[entry["id"]] = entry
            self._save()
        _tell_panel()
        return entry["id"]

    def drop(self, entry_id: str) -> None:
        with self._lock:
            self._seen.pop(entry_id, None)
            if self._now.pop(entry_id, None) is not None:
                self._save()
        _tell_panel()

    def step(self, entry_id: str, name: str, args: Any) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._now.get(entry_id)
            if entry is None:
                return None
            text = json.dumps(args, ensure_ascii=False, default=str) if args else ""
            one = {"name": name, "args": text[:_ARGS_CHARS], "how": DOING}
            entry["steps"] = [*entry["steps"], one][-_MAX_STEPS:]
            entry["last"] = time.time()
            self._save()
        return one

    def stepped(self, one: Dict[str, Any], ok: bool) -> None:
        with self._lock:
            one["how"] = DONE if ok else FAILED
            self._save()

    def entry(self, entry_id: Optional[str]) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._now.get(entry_id or "")

    def follow(self, entry_id: str, before: Dict[str, Any], seen: Any = None) -> None:
        """转到后台接着做的同一件事:前面做过的步骤、交代的时间、随话发来的图跟过来。"""
        with self._lock:
            if entry_id in self._now:
                self._now[entry_id].update(
                    {k: before[k] for k in ("steps", "at", "last", "account", "stretch", "also") if k in before}
                )
                if seen is not None:
                    self._seen[entry_id] = seen
                self._save()

    def note(self, entry_id: str, account: str) -> None:
        """一趟没做完停下来时,它自己交代的话。"""
        with self._lock:
            if entry_id in self._now:
                self._now[entry_id].update(account=account[:_ACCOUNT_CHARS], stretch=True)
                self._save()

    def also(self, entry_id: str, said: str) -> None:
        """还没轮到做的时候他又说的:记在同一笔里。"""
        with self._lock:
            if entry_id in self._now:
                self._now[entry_id].update(also=[*self._now[entry_id].get("also", []), said], stretch=True)
                self._save()

    def take_left(self) -> List[Dict[str, Any]]:
        """断在半路的归这一轮管;真接手的那一刻才从盘上划掉(:meth:`drop`)。"""
        with self._lock:
            left, self.left = self.left, []
            self._now.update({e["id"]: e for e in left})
        return left

    def in_hand(self) -> List[Dict[str, Any]]:
        """此刻手上的每一件事(一件一份拷贝)。``waiting``:正停着等你点头或回答。"""
        with self._lock:
            return [{**e, "steps": list(e["steps"]), "waiting": i in self._asking} for i, e in self._now.items()]

    def asking(self, entry_id: str, now: bool) -> None:
        with self._lock:
            (self._asking.append if now else self._asking.remove)(entry_id)
        _tell_panel()

    def has(self, entry_id: Optional[str]) -> bool:
        return entry_id in self._now

    def words(self, entry_id: Optional[str]) -> str:
        with self._lock:
            return (self._now.get(entry_id) or {}).get("message", "")

    def seen(self, entry_id: Optional[str]) -> Any:
        with self._lock:
            return self._seen.get(entry_id)

    def saved(self) -> None:
        """等写盘那条线程把手上的写完。"""
        self._writer.submit(lambda: None).result()


_unfinished: Optional[Unfinished] = None
_creating = threading.Lock()
_running: Set["asyncio.Task[None]"] = set()


def get_unfinished() -> Unfinished:
    global _unfinished
    with _creating:
        if _unfinished is None:
            _unfinished = Unfinished()
        return _unfinished


def reset_unfinished() -> None:
    """丢掉内存里的那份,下次用时重新从盘上读(测试用)。"""
    global _unfinished
    _unfinished = None


# ── 做的时候记 ───────────────────────────────────────────────────────────────


def begin(message: Any, *, source: str, device_id: str = "", session_id: str = "", seen: Any = None) -> Any:
    """一件事开始。返回交给 :func:`end` 的凭据;不用记的返回 ``None``。``seen``:随这句话发来的图片 / 声音。"""
    from core.presence_line import BACKGROUND_SOURCES

    if not isinstance(message, str) or not message.strip() or get_unfinished().has(_current.get()):
        return None  # 空的,或者是一件正在做的事里面的一步
    if source in BACKGROUND_SOURCES or source in _NOT_KEPT:
        return None
    entry = {
        "id": uuid.uuid4().hex[:12],
        "message": message,
        "source": source,
        "device_id": device_id or "",
        "session_id": session_id or "",
        "seen": bool(seen),
        "at": time.time(),
        "steps": [],
    }
    return _current.set(get_unfinished().add(entry, seen))


def now() -> Optional[Dict[str, Any]]:
    """此刻在做的这件事的那一笔(步骤会接着往里记);不用记的为 ``None``。"""
    return get_unfinished().entry(_current.get())


def words_now() -> str:
    """此刻在做的这件事,用户原来是怎么说的(一字不改)。不在一件事里、或不是人说的(到点自己来做的)为空。"""
    return get_unfinished().words(_current.get())


def seen_now() -> Any:
    """此刻在做的这件事,用户随话发来的图片 / 声音(MultiModalContext);没有为 ``None``。"""
    return get_unfinished().seen(_current.get())


def end(token: Any) -> None:
    """这件事有结果了(做成、没做成、被叫停都算)。"""
    entry_id = _current.get()
    if token is None or entry_id is None:
        return
    get_unfinished().drop(entry_id)
    _current.reset(token)


@contextlib.contextmanager
def waiting_for_you() -> Iterator[None]:
    """这段时间里停着等你:面板上照实说,不说成在做。"""
    entry_id = _current.get()
    if not entry_id:
        yield
        return
    book = get_unfinished()
    book.asking(entry_id, True)
    try:
        yield
    finally:
        book.asking(entry_id, False)


def keeps_steps(dispatch: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """装在调工具的那个方法上:开始记一笔,做完补上成没成。"""

    from core import side_talk
    from core.tool_permissions import within_its_own_limit

    @functools.wraps(dispatch)
    async def one_step(self: Any, tool_name: str, arguments: dict) -> Any:
        entry_id = _current.get()
        one = get_unfinished().step(entry_id, tool_name, arguments) if entry_id else None
        side_talk.acts()
        result = await within_its_own_limit(tool_name, arguments, dispatch(self, tool_name, arguments))
        side_talk.did(tool_name, arguments, result)
        if one is not None:
            get_unfinished().stepped(one, bool(isinstance(result, dict) and result.get("success")))
        return result

    return one_step


# ── 回来以后接着做 ───────────────────────────────────────────────────────────


def pick_up() -> int:
    """启动时调一次:断在半路的事各起一个后台任务接着做。返回有几件。"""
    left = get_unfinished().take_left()
    for entry in left:
        task = asyncio.get_running_loop().create_task(_carry_on(entry))
        _running.add(task)
        task.add_done_callback(_running.discard)
    if left:
        logger.info("上次断在半路的事 %d 件", len(left))
    return len(left)


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 60 else text[:60] + "…"


def asked(entry: Dict[str, Any]) -> str:
    """你当初是怎么说的(接着做的那一趟,外面还包着交代)。"""
    words = entry["message"]
    return words.split(_AGAIN, 1)[1].split("\n")[0] if _AGAIN in words else words


def _also(entry: Dict[str, Any]) -> List[str]:
    return [f"他后来又说:{';'.join(entry['also'])}(和前面对不上的,以后说的为准)"] if entry.get("also") else []


def not_begun(entry: Dict[str, Any], why: str) -> str:
    """他说的时候没能办成、一步都还没动手的:回头办时交代的话。"""
    when = time.strftime("%m-%d %H:%M", time.localtime(entry["at"]))
    lines = [f"这句是他 {when} 说的,当时{why},没能答他;现在通了。", *_also(entry)]
    lines.append("该做的做完再告诉他;隔得久了、现在做已经不合适的,先问他一声。")
    return "\n".join(lines)


def so_far(entry: Dict[str, Any], *why: str) -> str:
    """一件没做完的事做到哪了:交还给智能体接着做时说的话。"""
    lines = [*why, *_also(entry)]
    if entry.get("account"):
        lines.append(f"上一趟停下时你自己交代的:{entry['account']}")
    steps = entry.get("steps") or []
    if steps:
        lines.append("做过的:")
        lines += [f"- {s['name']} {s['args']} → {s['how']}" for s in steps]
        lines.append("先看清楚实际做到哪了,做成了的别再做一遍,尤其是「不知道做没做完」的那步。")
    lines.append("接着往下做,全做完了再回答他,不用问他要不要接着做。")
    return "\n".join(lines)


def _asked_again(entry: Dict[str, Any]) -> str:
    """断了以后交还给智能体的那段话:原话 + 做到哪了。"""
    when = time.strftime("%H:%M", time.localtime(entry["at"]))
    lines = [f"[{when} {_AGAIN}{so_far(entry, entry['message'])}"]
    steps = entry.get("steps") or []
    if any(s["name"] == "devices__plan" and s["how"] == DOING for s in steps):
        ids = _plans(entry.get("session_id", ""))
        if ids:
            lines.append(f"那份多设备计划已经在自己接着做,别重新交;用 devices__plan 的 plan_id 看结果:{ids}")
    if entry.get("seen"):
        lines.append("(当时附的图片 / 声音没留下来)")
    return "\n".join(lines)


def _plans(session_id: str) -> str:
    from core.task_plan import unfinished_plans

    return "、".join(p["plan_id"] for p in unfinished_plans() if p.get("session_id", "") == session_id)


async def _carry_on(entry: Dict[str, Any]) -> None:
    from core.speaking_up import do_and_tell, tell_person

    device_id = entry.get("device_id", "")
    await _person_is_back(device_id)
    said = _short(asked(entry))
    when = time.strftime("%m-%d %H:%M", time.localtime(entry["at"]))
    get_unfinished().drop(entry["id"])
    if entry["source"] == SOURCE and not entry.get("stretch"):
        text = f"「{said}」接着做的时候又断了,先不自动试了。要再来一次跟我说一声。"
    elif time.time() - entry.get("last", entry["at"]) > STILL_FRESH_S:
        text = f"「{said}」({when} 交代的)做到一半断了,没做完。要接着做就跟我说一声。"
    else:
        await do_and_tell(
            _asked_again(entry), source=SOURCE, device_id=device_id, session_id=entry.get("session_id", ""), about=said
        )
        return
    await tell_person(text, source=SOURCE, device_id=device_id)


async def _person_is_back(device_id: str) -> None:
    from core.approval_gate import desktop_reachable
    from core.presence_line import is_local_body
    from core.task_plan import online

    deadline = time.monotonic() + WAIT_FOR_PERSON_S
    while time.monotonic() < deadline:
        if desktop_reachable() if is_local_body(device_id) else online(device_id):
            return
        await asyncio.sleep(1.0)


__all__ = ["begin", "end", "get_unfinished", "keeps_steps", "pick_up", "reset_unfinished"]
