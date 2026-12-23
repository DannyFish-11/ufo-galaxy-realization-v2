"""到点提醒、到点做事 —— 你说「三点提醒我开会」「每天早上八点看看新闻讲给我」,到时候它自己来。

两种:

* ``remind``:到点把那句话说给你。不问模型,断网、模型没起来也照样提醒;
* ``do``:到点让智能体去做这件事,做完把结果告诉你。走的是和你说话同一条路(``handle_request``、同一条
  对话主线),所以能用的工具一样、危险动作照样先问你 —— 定下这件事本身不用另外批。

**存盘**(``$GALAXY_DATA_DIR/schedule.json``),重启照旧。电脑关着时错过的,开机后补一次并说明本来是几点;
重复的不管错过几次只补一次。在哪台设备上托付的,就在那台设备上告诉你,要你点头的也问到那里。

没有自己的循环:``core/periodic_maintenance`` 那个循环每几秒看一眼有没有到点的(:func:`fire_due`)。
日历的提前提醒、计时器(``Node_123`` / ``Node_23``)也是往这里放一条,不各自再搭一套。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, FrozenSet, List, Optional, Set

logger = logging.getLogger("Galaxy.Schedule")

SOURCE = "schedule"
_FILE = "schedule.json"
#: 晚了这么多秒以上才说明「本来是几点」
LATE_S = 120.0
#: cron 五段各自的范围
_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
#: 找下一次最多往后看多少天(2 月 29 日这类要四年)
_LOOK_AHEAD_DAYS = 366 * 4 + 1

SCHEDULE_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "schedule__set",
            "description": (
                "定一件到点的事:提醒对方(remind),或到点由你去做、做完告诉对方(do)。到点它自己会来,不用等着。"
                "时间三选一:at(某个时刻)、after_minutes(过多久)、every(重复)。时间按上下文里的「此刻」算。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "what": {
                        "type": "string",
                        "description": "remind:到点要说的那句话;do:到点要做什么,写完整,到时候只看得到这句",
                    },
                    "kind": {"type": "string", "enum": ["remind", "do"], "description": "默认 remind"},
                    "at": {"type": "string", "description": "本地时间,如 2026-03-05T15:00"},
                    "after_minutes": {"type": "number", "description": "多少分钟以后"},
                    "every": {
                        "type": "string",
                        "description": "重复:cron 五段「分 时 日 月 星期」,如每天 8 点「0 8 * * *」、工作日 9 点半「30 9 * * 1-5」",
                    },
                },
                "required": ["what"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule__list",
            "description": "看现在定了哪些到点的事:内容、下一次什么时候、上一次做得怎么样。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule__cancel",
            "description": "取消一件到点的事。id 从 schedule__list 或当时定下时的返回里拿。",
            "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        },
    },
]


# ── 时间 ─────────────────────────────────────────────────────────────────────


def _field(text: str, low: int, high: int) -> FrozenSet[int]:
    values: Set[int] = set()
    for part in text.split(","):
        span, _, step = part.partition("/")
        if span == "*":
            first, last = low, high
        else:
            a, dash, b = span.partition("-")
            first = int(a)
            last = int(b) if dash else (high if step else first)
        if not (low <= first <= last <= high) or (step and int(step) < 1):
            raise ValueError(part)
        values.update(range(first, last + 1, int(step) if step else 1))
    return frozenset(values)


def next_time(every: str, after: datetime) -> datetime:
    """``every``(cron 五段,本地时间)在 ``after`` 之后的下一次。写错了抛 ``ValueError``。

    「日」和「星期」都限定了时,有一个对上就算 —— 与标准 cron 一致。
    """
    parts = every.split()
    if len(parts) != 5:
        raise ValueError("every 要写成五段:分 时 日 月 星期")
    try:
        minutes, hours, days, months, weekdays = (_field(p, *r) for p, r in zip(parts, _RANGES))
    except ValueError as exc:
        raise ValueError(f"every 里这一段看不懂:{exc}") from exc
    weekdays = frozenset(d % 7 for d in weekdays)
    either = not parts[2].startswith("*") and not parts[4].startswith("*")
    start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for ahead in range(_LOOK_AHEAD_DAYS):
        day = start.date() + timedelta(days=ahead)
        by_day, by_week = day.day in days, day.isoweekday() % 7 in weekdays
        if day.month not in months or not (by_day or by_week if either else by_day and by_week):
            continue
        for hour in sorted(hours):
            for minute in sorted(minutes):
                when = datetime(day.year, day.month, day.day, hour, minute)
                if when >= start:
                    return when
    raise ValueError(f"「{every}」永远不会到")


def _say(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


# ── 存 ───────────────────────────────────────────────────────────────────────


class Schedule:
    """定下的事。节点在各自的线程里也会来放,所以带锁;每次改动当场写盘。"""

    def __init__(self, path: str = "") -> None:
        from core.data_paths import data_path

        self._path = path or data_path(_FILE)
        self._lock = threading.Lock()
        self._items: Dict[str, Dict[str, Any]] = {}
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                self._items = {i["id"]: i for i in json.load(fh)["items"]}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("定时的事读不出来(%s): %s", self._path, exc)

    def _save(self) -> None:
        from core.atomic_json import atomic_write_json

        os.makedirs(os.path.dirname(os.path.abspath(self._path)), exist_ok=True)
        atomic_write_json(self._path, {"items": list(self._items.values())})

    def add(
        self,
        what: str,
        *,
        at: Optional[datetime] = None,
        every: str = "",
        kind: str = "remind",
        device_id: str = "",
        id: str = "",
    ) -> Dict[str, Any]:
        """放一条;``id`` 相同就是改。返回放进去的那条。"""
        when = next_time(every, datetime.now()) if every else at
        if when is None:
            raise ValueError("没说什么时候")
        item = {
            "id": id or uuid.uuid4().hex[:8],
            "what": what,
            "kind": kind,
            "every": every,
            "next_at": when.timestamp(),
            "device_id": device_id,
            "created_at": time.time(),
        }
        with self._lock:
            self._items[item["id"]] = item
            self._save()
        return item

    def cancel(self, item_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._items.pop(item_id, None)
            if item is not None:
                self._save()
        return item

    def items(self) -> List[Dict[str, Any]]:
        with self._lock:
            return sorted((dict(i) for i in self._items.values()), key=lambda i: i["next_at"])

    def take_due(self, now: float) -> List[Dict[str, Any]]:
        """取出到点的:一次性的拿掉,重复的排到下一次(从现在算,错过几次都只补这一次)。"""
        with self._lock:
            due = [dict(i) for i in self._items.values() if i["next_at"] <= now]
            for item in due:
                if item["every"]:
                    upcoming = next_time(item["every"], datetime.fromtimestamp(now))
                    self._items[item["id"]]["next_at"] = upcoming.timestamp()
                else:
                    del self._items[item["id"]]
            if due:
                self._save()
        return due

    def note(self, item_id: str, outcome: str) -> None:
        with self._lock:
            if item_id in self._items:
                self._items[item_id].update(last_at=time.time(), last_outcome=outcome)
                self._save()


_schedule: Optional[Schedule] = None
_creating = threading.Lock()
_running: Set["asyncio.Task[None]"] = set()


def get_schedule() -> Schedule:
    global _schedule
    with _creating:
        if _schedule is None:
            _schedule = Schedule()
        return _schedule


def reset_schedule() -> None:
    """丢掉内存里的那份,下次用时重新从盘上读(测试用)。"""
    global _schedule
    _schedule = None


# ── 到点 ─────────────────────────────────────────────────────────────────────


def fire_due(now: Optional[float] = None) -> int:
    """到点的各起一个后台任务,立刻返回 —— 一件事做几分钟,不该挡住下一件的提醒。"""
    due = get_schedule().take_due(time.time() if now is None else now)
    for item in due:
        task = asyncio.get_running_loop().create_task(_fire(item))
        _running.add(task)
        task.add_done_callback(_running.discard)
    return len(due)


async def _fire(item: Dict[str, Any]) -> None:
    from core.speaking_up import tell_person

    late = time.time() - item["next_at"] > LATE_S
    device_id = item.get("device_id", "")
    if item["kind"] == "remind":
        text = item["what"] + (f"(本来是 {_say(item['next_at'])} 提醒你的,当时没开着)" if late else "")
        await tell_person(text, source=SOURCE, device_id=device_id)
        get_schedule().note(item["id"], "提醒了")
        return
    try:
        out = await _do(item, late)
        text, ok = str(out.get("response") or "").strip(), bool(out.get("success"))
        why = str(out.get("error") or "")
    except Exception as exc:  # noqa: BLE001 — 没做成要说,不能悄悄没了
        logger.warning("定时的事没做成 %s: %s", item["id"], exc)
        text, ok, why = "", False, str(exc)
    if text:
        await tell_person(text, source=SOURCE, device_id=device_id, recorded=ok)
    elif not ok:
        await tell_person(f"到点该做的「{item['what']}」没做成:{why or '没说原因'}", source=SOURCE, device_id=device_id)
    get_schedule().note(item["id"], "做完了" if ok else f"没做成:{(why or text)[:120]}")


async def _do(item: Dict[str, Any], late: bool) -> Dict[str, Any]:
    from core.conversation_mainline import mainline_session_id
    from core.desktop_presence_runtime import get_desktop_presence_runtime

    when = _say(item["next_at"]) + (",当时没开着,现在补做" if late else "")
    return await get_desktop_presence_runtime().handle_request(
        message=f"[定时的事到点了:{when}] {item['what']}",
        source=SOURCE,
        device_id=item.get("device_id") or None,
        session_id=mainline_session_id(create=True) or None,
    )


# ── 智能体的工具 ─────────────────────────────────────────────────────────────


def _shown(item: Dict[str, Any]) -> Dict[str, Any]:
    out = {"id": item["id"], "what": item["what"], "kind": item["kind"], "next": _say(item["next_at"])}
    if item["every"]:
        out["every"] = item["every"]
    if item.get("last_at"):
        out["last"] = f"{_say(item['last_at'])} {item['last_outcome']}"
    return out


def _origin() -> str:
    from core.liminal_activity import current_runtime_session

    session = current_runtime_session()
    if session is None or getattr(session, "desktop_originated", True):
        return ""
    return str(getattr(session, "origin_device_id", "") or "")


def _set(args: Dict[str, Any]) -> Dict[str, Any]:
    what = str(args.get("what") or "").strip()
    kind = str(args.get("kind") or "remind")
    given = [k for k in ("at", "after_minutes", "every") if args.get(k) not in (None, "")]
    if not what:
        raise ValueError("what 不能为空")
    if kind not in ("remind", "do"):
        raise ValueError("kind 只有 remind 和 do")
    if len(given) != 1:
        raise ValueError("at、after_minutes、every 给一个,且只给一个")
    now, at = datetime.now(), None
    if given == ["at"]:
        try:
            at = datetime.fromisoformat(str(args["at"]).strip())
        except ValueError as exc:
            raise ValueError("at 要写成 2026-03-05T15:00 这样的本地时间") from exc
        if at.tzinfo:
            at = at.astimezone().replace(tzinfo=None)
        if at <= now:
            raise ValueError(f"{at:%Y-%m-%d %H:%M} 已经过了,现在是 {now:%Y-%m-%d %H:%M}")
    elif given == ["after_minutes"]:
        minutes = float(args["after_minutes"])
        if minutes <= 0:
            raise ValueError("after_minutes 要大于 0")
        at = now + timedelta(minutes=minutes)
    item = get_schedule().add(what, at=at, every=str(args.get("every") or ""), kind=kind, device_id=_origin())
    return _shown(item)


async def dispatch_schedule_tool(action: str, arguments: Dict[str, Any], *, session_id: str = "") -> Dict[str, Any]:
    """``schedule__set`` / ``schedule__list`` / ``schedule__cancel``。"""
    args = arguments or {}
    if action == "set":
        try:
            return {"success": True, "result": _set(args)}
        except (ValueError, OverflowError) as exc:
            return {"success": False, "error": str(exc)}
    if action == "list":
        return {"success": True, "result": {"items": [_shown(i) for i in get_schedule().items()]}}
    if action == "cancel":
        gone = get_schedule().cancel(str(args.get("id") or ""))
        if gone is None:
            return {"success": False, "error": "没有这个 id;用 schedule__list 看看现在有哪些"}
        return {"success": True, "result": {"cancelled": gone["what"]}}
    return {"success": False, "error": f"没有 schedule__{action}"}


__all__ = [
    "SCHEDULE_TOOLS",
    "Schedule",
    "dispatch_schedule_tool",
    "fire_due",
    "get_schedule",
    "next_time",
    "reset_schedule",
]
