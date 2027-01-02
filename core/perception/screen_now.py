"""core.perception.screen_now — 操作电脑时,此刻的屏幕长什么样。

覆盖层隔几秒送来一张屏幕画面(``DesktopPerceptionStore``),陪聊够用;操作电脑不够:点完一下再看,看到的
多半还是**点之前**那一张,于是同一处再点一遍。所以动手时自己当场截,而且模型在想的时候也一直看着。

等多久不写死:点下去到画面开始动、动完静下来各用了多久,边做边量(:class:`Pace`),慢的电脑自然多等,快的少等。
没人动手也一直在动的地方(视频、动画、走着的钟)认得出来,不拿它当「有反应」。

看不看得见仍由感知说了算:感知没开、没授权、按了隐私暂停,这里就什么都不给 —— 当场截只是更快,不是另开一只眼。
自己截不了的环境(如 Wayland)退回感知那张,并等到一张动手**之后**的。
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, Optional, Tuple

logger = logging.getLogger("Galaxy.ScreenNow")

#: 看画面稳没稳的间隔;动手后至少等这么久再看(秒)。
_POLL_S = 0.12
#: 模型在想、画面又没动静时,隔这么久看一眼(秒)。截一张越慢,看得越稀(最多占这么多分之一的时间)。
_WATCH_S = 0.3
_WATCH_SHARE = 6
#: 自己截不了时,最多等感知送来一张新的多久(秒)。它每 2 秒送一次。
_WAIT_FOR_FRAME_S = 3.0
#: 缩小 4 倍后的灰度图里,变了的点:多于前者算「有反应」(光标闪不算),少于后者(占比)算「静下来了」。
_REACTED_PX = 12
_STILL_FRACTION = 0.002
_CARET_WIDE = 2
#: 接着做下一步之前:要点的那一小块(缩小图上左右 / 上下各几个点)变了超过 _SPOT_CHANGED,就不是刚才那个东西了;
#: 不指位置的动作(打字、按键)看整屏,变了超过 _PAGE_CHANGED 就是换了页。
_SPOT = (10, 4)
_SPOT_CHANGED = 0.2
_PAGE_CHANGED = 0.3
#: 两眼看的是不是同一页:打几个字、弹个菜单还是那一页;变了这么多就是另一页。
_ANOTHER_PAGE = 0.1
#: 自己在动的地方按这么大一格记(缩小图上的点);隔半秒以上又动了记一次,几秒不动就忘掉。
_TILE = 16
_ALONE_EVERY_S, _ALONE_FADES_S, _ALONE, _ALONE_MOST = 0.5, 5.0, 2.2, 5.0
#: 动手之后这么久(秒)还没停的,也当它是自己在动(平常的反应早该停了)。
_TOO_LONG_S = 1.0


def _grab() -> Any:
    """主屏,与 pyautogui 的坐标同一块。"""
    from PIL import ImageGrab

    return ImageGrab.grab()


def moved(a: Any, b: Any, counts: Any = None) -> int:
    """两张画面差了多少个点。``counts``:只数这张图上亮着的地方。"""
    from PIL import ImageChops

    if a.size != b.size:
        return a.size[0] * a.size[1]
    d = ImageChops.difference(a, b)
    return sum((ImageChops.multiply(d, counts) if counts is not None else d).histogram()[16:])


def news(a: Any, b: Any, counts: Any = None) -> int:
    """从 ``a`` 到 ``b`` 有多少新东西:0 一样(光标闪不算);1 只变了一点点(页码换了个数字,也可能只是钟走了一格);2 变了。"""
    from PIL import ImageChops

    if moved(a, b, counts) >= _REACTED_PX:
        return 2
    d = ImageChops.difference(a, b)
    box = (ImageChops.multiply(d, counts) if counts is not None else d).point(lambda v: 255 if v >= 16 else 0).getbbox()
    return 1 if box is not None and box[2] - box[0] > _CARET_WIDE else 0


def another_page(a: Any, b: Any) -> bool:
    """两眼看的不是同一页(换了程序、翻了页)。"""
    return moved(a, b) > _ANOTHER_PAGE * b.size[0] * b.size[1]


def _still(a: Any, b: Any, counts: Any = None) -> bool:
    return moved(a, b, counts) <= _STILL_FRACTION * b.size[0] * b.size[1]


def _jpeg(img: Any) -> str:
    out = io.BytesIO()
    img.save(out, "JPEG", quality=80)
    return base64.b64encode(out.getvalue()).decode()


def enlarge(screen_b64: str, region: Any, whole: Any = None) -> Optional[str]:
    """把截图上的 ``region``(``[左, 上, 右, 下]``)放大了看。有没缩过的原图 ``whole`` 就从它上面取。范围不对返回 None。"""
    from PIL import Image

    from core.agent.multimodal_messages import MODEL_IMAGE_EDGE

    try:
        x0, y0, x1, y1 = (float(v) for v in region)
        shot = Image.open(io.BytesIO(base64.b64decode(screen_b64))).convert("RGB")
    except (TypeError, ValueError, OSError):
        return None
    source = whole if whole is not None else shot
    fx, fy = source.width / shot.width, source.height / shot.height
    box = (
        max(0, int(x0 * fx)),
        max(0, int(y0 * fy)),
        min(source.width, int(x1 * fx)),
        min(source.height, int(y1 * fy)),
    )
    if box[2] - box[0] < 8 or box[3] - box[1] < 8:
        return None
    part = source.crop(box)
    times = min(4.0, MODEL_IMAGE_EDGE / max(part.size))
    return _jpeg(part.resize((round(part.width * times), round(part.height * times)), Image.Resampling.LANCZOS))


class Pace:
    """这台电脑反应多快:动手到画面开始变、变完静下来,各用了多久。没量够之前用出厂值。"""

    def __init__(self) -> None:
        self._starts: Deque[float] = deque(maxlen=20)
        self._ends: Deque[float] = deque(maxlen=20)

    def saw(self, began: float, ended: Optional[float] = None) -> None:
        self._starts.append(began)
        if ended is not None:
            self._ends.append(ended)

    @staticmethod
    def _of(seen: Deque[float], times: float, least: float, most: float, until_known: float) -> float:
        if len(seen) < 3:
            return until_known
        slow = sorted(seen)[int(len(seen) * 0.9)]  # 按偏慢的那几次算,偶尔一次特别慢的不算
        return max(least, min(most, times * slow))

    def nothing_happens(self) -> float:
        """画面一直没动静,多久(秒)就当这一步本来就不改变画面。"""
        return self._of(self._starts, 1.5, 0.3, 3.0, 0.6)

    def longest(self) -> float:
        """动起来以后,最多等它静下来多久(秒)。"""
        return self._of(self._ends, 3.0, 1.0, 8.0, 3.0)


#: 一台电脑就一个脾气:这个进程里的任务共用。
_pace = Pace()


class ScreenNow:
    """一次任务里的眼睛。``look()`` 看一眼;``settle()`` 在动手之后等画面反应完;``page_turned()`` 在模型想的时候盯着。"""

    def __init__(self, grab: Callable[[], Any] = _grab, pace: Optional[Pace] = None) -> None:
        self._grab = grab
        self._can_grab = True
        self.pace = pace or _pace
        self.seen: Any = None  # 给模型看的那一眼(缩小的灰度图)
        self._recent: Any = None  # 最近截的一张
        self._quiet_since = 0.0  # 动了手而画面没动静:从什么时候动的手(慢半拍的反应要算在它头上)
        self._alone: Dict[int, Tuple[float, float]] = {}  # 哪一格 → (自己动过几次,上次什么时候)
        self.size: Optional[Tuple[int, int]] = None  # 屏幕原本多大(给出去的图可能缩过)
        self.whole: Any = None  # 给模型看的那一眼,没缩过的(要放大看哪一块时从这里取)

    @staticmethod
    def _perceived() -> Any:
        from core.perception.desktop_perception_store import get_desktop_perception_store

        return get_desktop_perception_store()

    def _looking(self) -> bool:
        """感知此刻开着、没被按暂停,而且真有画面。等画面静下来的那几下也算看。"""
        return bool(self._perceived().snapshot_media().get("screen_b64"))

    async def _shot(self) -> Any:
        """当场截一张 ``(整张, 缩小的灰度图)``;截不了返回 None。"""

        def shoot() -> Any:
            img = self._grab().convert("RGB")
            return img, img.convert("L").reduce(4)

        if not self._can_grab or not self._looking():
            return None
        try:
            shot = await asyncio.to_thread(shoot)
        except Exception as exc:  # noqa: BLE001
            self._can_grab = False
            logger.info("自己截不了屏(%s),改用感知送来的画面", exc)
            return None
        self._recent = shot[1]
        return shot

    async def look(self) -> Optional[str]:
        """此刻的屏幕(JPEG 的 base64)。感知没在看就返回 None —— 绝不闭眼操作。"""
        seen = self._perceived().snapshot_media().get("screen_b64")
        if not seen:
            return None
        shot = await self._shot()
        if shot is None:
            self.seen = self.whole = None
            return seen
        self.whole, self.seen, self.size = shot[0], shot[1], shot[0].size
        return await asyncio.to_thread(self._encode, shot[0])

    # ── 比一比 ────────────────────────────────────────────────────────────

    def _alone_now(self, tile: int, t: float) -> float:
        score, at = self._alone.get(tile, (0.0, 0.0))
        return float(score * 0.5 ** ((t - at) / _ALONE_FADES_S))

    def _note_alone(self, before: Any, now: Any, known_only: bool = False) -> None:
        """没人动手,这两张之间却变了:变的那几格记一笔。``known_only``:刚动过手,只给早就认出来的那几格续上。"""
        from PIL import ImageChops

        if before is None or before.size != now.size or (known_only and not self._alone):
            return
        t = time.monotonic()
        tiles = ImageChops.difference(before, now).point(lambda v: 255 if v >= 16 else 0).reduce(_TILE)
        for i, v in enumerate(tiles.tobytes()):
            if v < 3 or t - self._alone.get(i, (0.0, 0.0))[1] < _ALONE_EVERY_S:
                continue
            score = self._alone_now(i, t)
            if score >= _ALONE or not known_only:
                self._alone[i] = (min(score + 1, _ALONE_MOST), t)

    def _counts(self, size: Tuple[int, int]) -> Any:
        """哪些地方变了才算数(自己一直在动的不算);都算返回 None。"""
        t = time.monotonic()
        busy = {i for i in self._alone if self._alone_now(i, t) >= _ALONE}
        if not busy:
            return None
        from PIL import Image

        cols, rows = -(-size[0] // _TILE), -(-size[1] // _TILE)
        tiles = Image.frombytes("L", (cols, rows), bytes(0 if i in busy else 255 for i in range(cols * rows)))
        return tiles.resize((cols * _TILE, rows * _TILE), Image.Resampling.NEAREST).crop((0, 0, *size))

    def news(self, a: Any, b: Any) -> int:
        """同 :func:`news`,自己一直在动的地方不算。"""
        return news(a, b, self._counts(b.size))

    async def _changed_at(self, spot: Optional[Tuple[int, int]]) -> Optional[bool]:
        """模型看过那一眼之后,``spot``(屏幕坐标;不给就看整屏)变了没有。看不了现场是 None。"""
        shot = await self._shot() if self.seen is not None else None
        if shot is None:
            return None
        before, now, limit = self.seen, shot[1], _PAGE_CHANGED
        if before.size != now.size:
            return True
        counts = self._counts(now.size)
        if spot is not None:
            (x, y), (dx, dy), (w, h) = (int(spot[0]) // 4, int(spot[1]) // 4), _SPOT, now.size
            box = (max(0, x - dx), max(0, y - dy), min(w, x + dx + 1), min(h, y + dy + 1))
            if box[0] >= box[2] or box[1] >= box[3]:
                return None
            before, now, limit = before.crop(box), now.crop(box), _SPOT_CHANGED
            counts = counts.crop(box) if counts is not None else None
        return moved(before, now, counts) > limit * now.size[0] * now.size[1]

    async def still_as_seen(self, spot: Optional[Tuple[int, int]] = None) -> bool:
        """还是不是模型看到的样子。说不准就算不是。"""
        return await self._changed_at(spot) is False

    async def moved_on(self, spot: Optional[Tuple[int, int]] = None) -> bool:
        """是不是**明摆着**已经变了。看不了现场不算。"""
        return await self._changed_at(spot) is True

    @staticmethod
    def _encode(img: Any) -> str:
        from core.agent.multimodal_messages import MODEL_IMAGE_EDGE

        img = img.copy()
        img.thumbnail((MODEL_IMAGE_EDGE, MODEL_IMAGE_EDGE))
        return _jpeg(img)

    # ── 等和盯 ────────────────────────────────────────────────────────────

    async def settle(self, longest: Optional[float] = None) -> None:
        """动手之后:画面有了反应并且静下来就回来。最多等 ``longest`` 秒;不给就按这台电脑平时的反应。"""
        t0, acted_at = time.monotonic(), time.time()
        limit = self.pace.longest() if longest is None else longest
        before, prev, began = self._recent, None, None
        self._quiet_since = 0.0
        while self._can_grab and time.monotonic() - t0 < limit:
            await asyncio.sleep(min(_POLL_S, limit))
            shot = await self._shot()
            if shot is None:
                break
            now, counts, waited = shot[1], self._counts(shot[1].size), time.monotonic() - t0
            if began is None and before is not None and moved(before, now, counts) >= _REACTED_PX:
                began = waited
            self._note_alone(prev, now, known_only=waited < max(_TOO_LONG_S, self.pace.nothing_happens()))
            if prev is not None and _still(prev, now, counts):
                if began is not None:
                    self.pace.saw(began, waited)
                    return
                if before is None:
                    return
                if waited >= self.pace.nothing_happens():
                    self._quiet_since = t0
                    return
            prev = now
        if self._can_grab:
            return  # 等满了,或者感知中途被关掉:下一眼 look() 会照实说看不见
        await asyncio.sleep(max(0.0, (1.0 if longest is None else longest) - (time.monotonic() - t0)))
        while time.monotonic() - t0 < _WAIT_FOR_FRAME_S:
            if self._perceived().screen_seen_at() >= acted_at + 0.5:
                return
            await asyncio.sleep(_POLL_S)

    async def page_turned(self) -> None:
        """模型在想的时候一直看着;它看的那一页已经换掉、新的也静下来了才回来(否则一直不回来)。"""
        prev, late, gap = self.seen, self._quiet_since, _POLL_S
        while prev is not None:
            await asyncio.sleep(gap)
            t = time.monotonic()
            shot = await self._shot()
            if shot is None:
                break
            now, counts = shot[1], self._counts(shot[1].size)
            if late and moved(self.seen, now, counts) >= _REACTED_PX:
                self.pace.saw(t - late)  # 这台电脑反应比等的时间还慢
                late = self._quiet_since = 0.0
            still = _still(prev, now, counts)
            if still and moved(self.seen, now, counts) > _PAGE_CHANGED * now.size[0] * now.size[1]:
                return
            self._note_alone(prev, now)
            prev, gap = now, max(_WATCH_S if still else _POLL_S, (time.monotonic() - t) * _WATCH_SHARE)
        await asyncio.Event().wait()

    async def wait_for_change(self, longest: float) -> None:
        """等着它加载 / 跑完:画面变了并且静下来就回来,最多等 ``longest`` 秒。"""
        t0, prev = time.monotonic(), self.seen
        while prev is not None and (left := longest - (time.monotonic() - t0)) > 0:
            await asyncio.sleep(min(_WATCH_S, left))
            shot = await self._shot()
            if shot is None:
                break
            now, counts = shot[1], self._counts(shot[1].size)
            if _still(prev, now, counts) and moved(self.seen, now, counts) >= _REACTED_PX:
                return
            self._note_alone(prev, now)
            prev = now
        await asyncio.sleep(max(0.0, longest - (time.monotonic() - t0)))
