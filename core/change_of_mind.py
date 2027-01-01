"""事情做到一半他又说了一句:正在做的那一趟当场听到,而不是另起一件事来抢同一块屏幕。

交事的一方(``core.voice_call_agent``)给每件事开一条 :class:`Course`,放进上下文变量里;真正在做的循环
(智能体主循环、操作电脑)各自来听:

* :meth:`Course.say` —— 他改口了。模型正在想的那一步作废,没动手的不动了,带着新的话重新想;
* :meth:`Course.hold` / :meth:`Course.go` —— 他刚开口,还不知道说什么:手先停在半空,最多停 ``_HOLD_S``;
* :meth:`Course.doing` —— 反过来,做的一方每动一下手就说一声正在做什么,说话的一方嘴上说的才跟屏幕上对得上。

没人开过 ``Course`` 的任务里,这些都什么也不做。面板打字、定时任务的由 :mod:`core.side_talk` 开。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional

#: 他一开口,手最多停这么久(秒):背景里的说话声不能把事情一直按住。
_HOLD_S = 8.0

_current: ContextVar[Optional["Course"]] = ContextVar("galaxy_course", default=None)


class Course:
    """一件正在做的事,途中听得进话。"""

    def __init__(self) -> None:
        self.words: List[str] = []
        #: 主循环听到第几句 / 任何一层听到第几句
        self.told = self.heard = 0
        #: 此刻正在做什么(只留最新的);``on_doing`` 每动一下叫一次
        self.now = ""
        self.on_doing: Optional[Callable[[str], None]] = None
        self._came = asyncio.Event()
        self._free_at = 0.0
        self._go = asyncio.Event()

    def doing(self, what: str) -> None:
        self.now = what
        if self.on_doing is not None:
            self.on_doing(what)

    def say(self, text: str) -> None:
        self.words.append(text)
        self._came.set()
        self.go()

    def hold(self) -> None:
        if self._free_at <= time.monotonic():
            self._go.clear()
            self._free_at = time.monotonic() + _HOLD_S

    def go(self) -> None:
        self._free_at = 0.0
        self._go.set()

    async def clear_to_act(self) -> None:
        left = self._free_at - time.monotonic()
        if left > 0:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._go.wait(), timeout=left)

    @property
    def unheard(self) -> List[str]:
        return self.words[self.heard :]


def current() -> Optional[Course]:
    """此刻在做的这件事开着的那一条;没人开过为 ``None``。"""
    return _current.get()


@contextlib.contextmanager
def on_course(course: Course) -> Iterator[None]:
    token = _current.set(course)
    try:
        yield
    finally:
        _current.reset(token)


class Ear:
    """里层循环(操作电脑)的耳朵:只听这一趟开始之后、主循环还没听过的话。"""

    def __init__(self) -> None:
        self._course = _current.get()
        self._at = self._course.told if self._course else 0

    @property
    def news(self) -> bool:
        return self._course is not None and len(self._course.words) > self._at

    def take(self) -> List[str]:
        if self._course is None:
            return []
        new, self._at = self._course.words[self._at :], len(self._course.words)
        self._course.heard = max(self._course.heard, self._at)
        self._course._came.clear()
        return new

    def doing(self, what: str) -> None:
        """正在做什么,告诉说话的那一边。"""
        if self._course is not None:
            self._course.doing(what)

    async def clear_to_act(self) -> bool:
        """要动手了:他正开口就先停住。返回 False = 他改口了,这一步别做。"""
        if self._course is not None:
            await self._course.clear_to_act()
        return not self.news

    async def unless_changed(self, thinking: Awaitable[Any]) -> Any:
        """等 ``thinking`` 想完;途中他改口就不等了(作废),返回 None。"""
        if self._course is None:
            return await thinking
        task, came = asyncio.ensure_future(thinking), asyncio.ensure_future(self._course._came.wait())
        try:
            await asyncio.wait({task, came}, return_when=asyncio.FIRST_COMPLETED)
            return None if self.news else await task
        finally:
            for t in (task, came):
                t.cancel()


def changed() -> bool:
    """主循环:有没有还没听到的话。"""
    course = _current.get()
    return course is not None and len(course.words) > course.told


def take_in(messages: List[Dict[str, Any]]) -> bool:
    """主循环:把他途中说的话接到对话后面;没有就返回 False。"""
    course = _current.get()
    if course is None or not changed():
        return False
    new, course.told = course.words[course.told :], len(course.words)
    course.heard = max(course.heard, course.told)
    said = "\n".join(new)
    messages.append(
        {
            "role": "user",
            "content": f"{said}\n(这句是你做到一半时他说的,以这句为准:方向变了就改过来,已经做对的不用重做。)",
        }
    )
    return True


__all__ = ["Course", "Ear", "changed", "current", "on_course", "take_in"]
