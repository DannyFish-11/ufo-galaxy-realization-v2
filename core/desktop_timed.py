"""操作电脑:几个动作排好时间一起做 —— 第几毫秒开始、做多久,可以重叠(按住 W 的同时转视角、按住 Ctrl 点好几个)。

一个个做的时候,每一下都要单独走一趟,「同时」和「踩准时间」都做不到。这里把整张表交给专门的一条线程照着做。
途中看不到新画面,所以:最前面换了窗口就停(后面的是照着原来那个窗口想的),他改口、按 Esc 也停;
不管怎么停的,按着的键和鼠标一定松开。
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from core.computer_use_dialects import _coord_pair

#: 一次最多排这么久(毫秒):再久就该看一眼了。
LONGEST_MS = 30_000
#: 按一下是按多久;移过去之后隔多久再按;拖到头之后隔多久再松(松早了,最后那一截窗口还没收到)。
_TAP, _LAND, _LINGER = 50, 15, 50
#: 沿着移的时候,隔多久挪一下
_GLIDE = 10
_MOST_MOVES = 300
_BUTTONS = ("left", "right", "middle")
_UP, _MOVE, _DOWN = range(3)  # 同一毫秒里:先松、再移、再按


class Beat(NamedTuple):
    at: float
    rank: int
    what: str  # key / button / to / by / wheel
    arg: Any


def _number(move: Dict[str, Any], key: str, default: float) -> float:
    value = move.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= LONGEST_MS:
        raise ValueError(f'"{key}" 要写 0 到 {LONGEST_MS} 毫秒')
    return value


def _point(value: Any) -> Tuple[int, int]:
    point = _coord_pair(value)
    if point is None:
        raise ValueError("坐标要写成 [x, y]")
    return point


def _along(points: List[Tuple[int, int]], took: float) -> List[Tuple[float, Tuple[int, int]]]:
    """沿着这几个点匀速走,``took`` 毫秒走完:(第几毫秒, 在哪儿)。"""
    ends = [0.0]
    for a, b in zip(points, points[1:]):
        ends.append(ends[-1] + math.dist(a, b))
    steps = max(1, round(took / _GLIDE))
    found, leg = [], 0
    for n in range(1, steps + 1):
        gone = ends[-1] * n / steps
        while leg < len(points) - 2 and ends[leg + 1] < gone:
            leg += 1
        part = (gone - ends[leg]) / ((ends[leg + 1] - ends[leg]) or 1)
        (ax, ay), (bx, by) = points[leg], points[leg + 1]
        found.append((took * n / steps, (round(ax + (bx - ax) * part), round(ay + (by - ay) * part))))
    return found


def _one(move: Any) -> Tuple[List[Beat], Optional[Tuple[float, float]]]:
    """一条 → 一下下的动作,和它占着鼠标位置的那一段(不占是 None)。"""
    if not isinstance(move, dict):
        raise ValueError("每一条都要写成 {…}")
    kinds = [k for k in ("key", "click", "path", "turn", "scroll") if k in move]
    button = move.get("button")
    if len(kinds) > 1 or not (kinds or button):
        raise ValueError("写 key、click、path、turn、scroll 里的一样,或者只写 button")
    if button is not None and button not in _BUTTONS:
        raise ValueError(f"鼠标没有「{button}」键")
    at, lasts = _number(move, "at", 0), _number(move, "for", 0)
    kind = kinds[0] if kinds else ""

    if kind == "key":
        said = move["key"]
        keys = said if isinstance(said, list) else str(said).split("+") if len(str(said)) > 1 else [said]
        if not all(isinstance(k, str) and k for k in keys) or not keys:
            raise ValueError(f"按键写得不对:{said}")
        end = at + max(lasts, _TAP)
        return [b for k in keys for b in (Beat(at, _DOWN, "key", k), Beat(end, _UP, "key", k))], None

    if kind == "scroll":
        if isinstance(move["scroll"], bool) or not isinstance(move["scroll"], int):
            raise ValueError("scroll 写滚几格,整数")
        return [Beat(at, _DOWN, "wheel", move["scroll"])], None

    if kind == "turn":
        far = _point(move["turn"])
        beats, before = [], (0, 0)
        for t, (x, y) in _along([(0, 0), far], lasts):
            beats.append(Beat(at + t, _MOVE, "by", (x - before[0], y - before[1])))
            before = (x, y)
        return beats, None

    if kind == "path":
        if not isinstance(move["path"], list) or len(move["path"]) < 2:
            raise ValueError("path 至少写两个点")
        points = [_point(p) for p in move["path"]]
        begin = at + (_LAND if button else 0)
        end = begin + max(lasts, _TAP)
        beats = [Beat(at, _MOVE, "to", points[0])]
        beats += [Beat(begin + t, _MOVE, "to", p) for t, p in _along(points, end - begin)]
        if button:
            end += _LINGER
            beats += [Beat(begin, _DOWN, "button", button), Beat(end, _UP, "button", button)]
        return beats, (at, end)

    beats, down = [], at
    if kind == "click":
        down += _LAND
        beats.append(Beat(at, _MOVE, "to", _point(move["click"])))
    button, end = button or "left", down + max(lasts, _TAP)
    beats += [Beat(down, _DOWN, "button", button), Beat(end, _UP, "button", button)]
    return beats, (at, end) if kind else None


def lay_out(moves: Any) -> List[Beat]:
    """这张表 → 按时间排好的一下下。写得不对抛 ``ValueError``,说清是第几条、哪里不对;一下都不会先做。"""
    if not isinstance(moves, list) or not 0 < len(moves) <= _MOST_MOVES:
        raise ValueError(f'"moves" 要给 1 到 {_MOST_MOVES} 条')
    beats: List[Beat] = []
    busy: List[Tuple[float, float, int]] = []
    for n, move in enumerate(moves, 1):
        try:
            found, holds = _one(move)
        except ValueError as exc:
            raise ValueError(f"第 {n} 条:{exc}") from None
        beats += found
        if holds:
            busy.append((*holds, n))
    busy.sort()
    for (_, end, a), (start, _, b) in zip(busy, busy[1:]):
        if start < end:
            raise ValueError(f"鼠标只有一只:第 {a} 条还没完,第 {b} 条又要它去别处")
    beats.sort(key=lambda b: (b.at, b.rank))
    if beats[-1].at > LONGEST_MS + _LAND + _LINGER + _TAP:
        raise ValueError(f"一次最多排 {LONGEST_MS // 1000} 秒,做完先看一眼")
    return beats


def wrong_with(moves: Any) -> str:
    """这张表哪里写得不对;空串 = 能做。"""
    try:
        lay_out(moves)
    except ValueError as exc:
        return str(exc)
    return ""


def pressed_at(moves: Any) -> List[Tuple[int, int]]:
    """鼠标会在哪几个地方按下去(先移过去、再原地按的也算)。"""
    at, found = None, []
    for beat in lay_out(moves):
        if beat.what == "to":
            at = beat.arg
        elif beat.what == "button" and beat.rank == _DOWN and at is not None:
            found.append(at)
    return found


def play(beats: List[Beat], hands: Any, stop: threading.Event, window: Any) -> str:
    """照着做。返回为什么没做完;空串 = 全做了。

    ``hands``:``windows_client.autonomy.input_simulator.InputSimulator``;``window``:照着哪个窗口排的。
    """
    try:
        codes = {b.arg: hands.codes(b.arg) for b in beats if b.what == "key"}
    except ValueError as exc:
        return f"一下都没做:{exc}"
    held: Dict[Tuple[str, Any], int] = {}  # 正按着的;两条都要按着同一个键时,最后一条完了才松
    expected = {window}  # 该在最前面的窗口:排的时候那个,和自己点的那些

    def press(what: str, arg: Any, down: bool) -> None:
        for one in codes[arg] if what == "key" else [arg]:
            before = held.get((what, one), 0)
            held[what, one] = before + (1 if down else -1)
            if before == (0 if down else 1):
                hands.edge(what, one, down)

    began = time.monotonic()
    try:
        for n, beat in enumerate(beats):
            while True:
                left = beat.at / 1000 - (time.monotonic() - began)
                if stop.is_set():
                    return "做到一半被叫停了"
                front = hands.front()
                if front and front not in expected:
                    if left < 0.2 and all(b.rank == _UP for b in beats[n:]):
                        break  # 就差松手了:换窗口正是最后这一下的结果
                    return f"做到第 {time.monotonic() - began:.1f} 秒,最前面换了别的窗口,后面的没做"
                if left <= 0:
                    break
                time.sleep(min(left, 0.01))
            if beat.what in ("key", "button"):
                if beat.what == "button" and beat.rank == _DOWN:
                    expected.add(hands.under_pointer())
                press(beat.what, beat.arg, beat.rank == _DOWN)
            elif beat.what == "to":
                hands.point_at(*beat.arg)
            elif beat.what == "by":
                hands.nudge(*beat.arg)
            else:
                hands.wheel(beat.arg)
        return ""
    except OSError as exc:
        return f"做到第 {time.monotonic() - began:.1f} 秒,系统没收下:{exc}"
    finally:
        for (what, one), count in reversed(list(held.items())):
            if count > 0:
                try:
                    hands.edge(what, one, False)
                except OSError:
                    continue  # 别的还得松


_thread: Optional[ThreadPoolExecutor] = None


def runner(hands: Any, prepare: Callable[[], None]) -> Callable[..., Any]:
    """桌面自动化里的一个后端。``prepare``:在那条线程里先做的准备(坐标按真像素说)。"""
    global _thread
    if _thread is None:
        _thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="timed-hands", initializer=prepare)
    line = _thread

    async def run(_action: str, params: Dict[str, Any], _device_id: str) -> Dict[str, Any]:
        from core.approval_gate import gate_node_call
        from core.desktop_automation import DESKTOP_NODE

        beats, window = lay_out(params.get("moves")), hands.front()  # 等他点头的工夫,前面可能换了窗口
        verdict = await gate_node_call(DESKTOP_NODE, "together", params)  # 跟按住、拖动、组合键同一道门
        if not verdict.proceed:
            return {"success": False, "error": verdict.error}
        stop = threading.Event()
        try:
            why = await asyncio.get_running_loop().run_in_executor(line, play, beats, hands, stop, window)
        finally:
            stop.set()  # 被叫停时,那条线程看到它就松手
        return {"success": not why, "error": why}

    return run


__all__ = ["LONGEST_MS", "Beat", "lay_out", "play", "pressed_at", "runner", "wrong_with"]
