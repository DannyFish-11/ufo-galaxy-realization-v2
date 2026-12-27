"""core.perception.screen_now — 操作电脑时,此刻的屏幕长什么样。

覆盖层隔几秒送来一张屏幕画面(``DesktopPerceptionStore``),陪聊够用;操作电脑不够:点完一下再看,看到的
多半还是**点之前**那一张,于是同一处再点一遍。所以动手时自己当场截。

看不看得见仍由感知说了算:感知没开、没授权、按了隐私暂停,这里就什么都不给 —— 当场截只是更快,不是另开一只眼。
自己截不了的环境(如 Wayland)退回感知那张,并等到一张动手**之后**的。
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import time
from typing import Any, Callable, Optional, Tuple

logger = logging.getLogger("Galaxy.ScreenNow")

#: 看画面稳没稳的间隔;动手后至少等这么久再看(秒)。
_POLL_S = 0.12
#: 画面一直没动静,多久(秒)就当这一步本来就不改变画面。
_NOTHING_HAPPENS_S = 0.6
#: 自己截不了时,最多等感知送来一张新的多久(秒)。它每 2 秒送一次。
_WAIT_FOR_FRAME_S = 3.0
#: 缩小 4 倍后的灰度图里,变了的点:多于前者算「有反应」(光标闪不算),少于后者(占比)算「静下来了」。
_REACTED_PX = 12
_STILL_FRACTION = 0.002
#: 接着做下一步之前:要点的那一小块(缩小图上左右 / 上下各几个点)变了超过 _SPOT_CHANGED,就不是刚才那个东西了;
#: 不指位置的动作(打字、按键)看整屏,变了超过 _PAGE_CHANGED 就是换了页。
_SPOT = (10, 4)
_SPOT_CHANGED = 0.2
_PAGE_CHANGED = 0.3


def _grab() -> Any:
    """主屏,与 pyautogui 的坐标同一块。"""
    from PIL import ImageGrab

    return ImageGrab.grab()


def _moved(a: Any, b: Any) -> int:
    """两张画面差了多少个点。"""
    from PIL import ImageChops

    if a.size != b.size:
        return a.size[0] * a.size[1]
    return sum(ImageChops.difference(a, b).histogram()[16:])


class ScreenNow:
    """一次任务里的眼睛。``look()`` 看一眼;``settle()`` 在动手之后等画面反应完。"""

    def __init__(self, grab: Callable[[], Any] = _grab) -> None:
        self._grab = grab
        self._can_grab = True
        self._last: Any = None  # 上次看到的(缩小的灰度图)
        self.size: Optional[Tuple[int, int]] = None  # 屏幕原本多大(给出去的图可能缩过)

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
            return await asyncio.to_thread(shoot)
        except Exception as exc:  # noqa: BLE001
            self._can_grab = False
            logger.info("自己截不了屏(%s),改用感知送来的画面", exc)
            return None

    async def look(self) -> Optional[str]:
        """此刻的屏幕(JPEG 的 base64)。感知没在看就返回 None —— 绝不闭眼操作。"""
        seen = self._perceived().snapshot_media().get("screen_b64")
        if not seen:
            return None
        shot = await self._shot()
        if shot is None:
            return seen
        self._last, self.size = shot[1], shot[0].size
        return await asyncio.to_thread(self._encode, shot[0])

    async def still_as_seen(self, spot: Optional[Tuple[int, int]] = None) -> bool:
        """模型看过那一眼之后,``spot``(屏幕坐标;不给就看整屏)还是不是原来的样子。说不准就算不是。"""
        shot = await self._shot() if self._last is not None else None
        if shot is None or shot[1].size != self._last.size:
            return False
        before, now, limit = self._last, shot[1], _PAGE_CHANGED
        if spot is not None:
            (x, y), (dx, dy), (w, h) = (int(spot[0]) // 4, int(spot[1]) // 4), _SPOT, now.size
            box = (max(0, x - dx), max(0, y - dy), min(w, x + dx + 1), min(h, y + dy + 1))
            if box[0] >= box[2] or box[1] >= box[3]:
                return False
            before, now, limit = before.crop(box), now.crop(box), _SPOT_CHANGED
        return _moved(before, now) <= limit * now.size[0] * now.size[1]

    @staticmethod
    def _encode(img: Any) -> str:
        from core.agent.multimodal_messages import MODEL_IMAGE_EDGE

        img.thumbnail((MODEL_IMAGE_EDGE, MODEL_IMAGE_EDGE))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=80)
        return base64.b64encode(out.getvalue()).decode()

    async def settle(self, longest: float) -> None:
        """动手之后:画面有了反应并且静下来就回来,最多等 ``longest`` 秒。"""
        t0, acted_at = time.monotonic(), time.time()
        before, prev = self._last, None
        while self._can_grab and time.monotonic() - t0 < longest:
            await asyncio.sleep(min(_POLL_S, longest))
            shot = await self._shot()
            if shot is None:
                break
            now = shot[1]
            still = prev is not None and _moved(prev, now) <= _STILL_FRACTION * now.size[0] * now.size[1]
            waited = time.monotonic() - t0
            if still and (before is None or _moved(before, now) >= _REACTED_PX or waited >= _NOTHING_HAPPENS_S):
                return
            prev = now
        if self._can_grab:
            return  # 等满了,或者感知中途被关掉:下一眼 look() 会照实说看不见
        await asyncio.sleep(max(0.0, longest - (time.monotonic() - t0)))
        while time.monotonic() - t0 < _WAIT_FOR_FRAME_S:
            if self._perceived().screen_seen_at() >= acted_at + longest / 2:
                return
            await asyncio.sleep(_POLL_S)
