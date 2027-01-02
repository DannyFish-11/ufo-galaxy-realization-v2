"""操作电脑:模型写出一个动作就做一个,不等它整段写完;做没做出名堂看画面,不数步数。

* :class:`Thought` —— 看一眼之后模型正在想的这一段。字是一点点流出来的,写完整的动作先拿走去做,后面的接着写。
  中途换了一家模型、前面写的作废时:一个都没拿走就当没发生;已经拿走去做了,剩下的不要,重新看一眼。
* :class:`Headway` —— 有没有往前走:每次看屏幕,跟看过的画面比。有新画面就一直做下去;总是老样子、来回兜圈子,
  先把这个事实告诉模型让它换办法,还不行才停。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional

from core.computer_use_dialects import translate_sequence
from core.llm_stream import TokenStream

logger = logging.getLogger("Galaxy.ComputerUseThought")

Action = Dict[str, Any]

#: 连着这么多次看屏幕都没有新东西就停;其中只是在等的(每次等得比上次久)多给几次。
NOWHERE = 6
WAITED_IN_VAIN = 8
#: 连着这么多次就告诉模型。
TELL_IT = 2
#: 记住最近看过的多少个画面。
_REMEMBER = 60


class _Written:
    """一点点流出来的字 → 已经写完整的动作。只认一开头就是动作的回复;别的(先讲一段话、厂商自己的格式)等整段。"""

    def __init__(self) -> None:
        self.count = 0
        self._text, self._begun, self._off = "", False, False

    def _begin(self) -> bool:
        head = self._text.lstrip()
        if head.startswith("<think>"):  # 它自己在琢磨,里面写的动作不算数
            end = head.find("</think>")
            head = head[end + 8 :].lstrip() if end >= 0 else ""
        if head.startswith("```"):
            head = head[head.find("\n") + 1 :].lstrip() if "\n" in head else ""
        if not head or "<think>".startswith(head) or "```".startswith(head):
            return False
        self._text, self._begun, self._off = head, True, head[0] not in "[{"
        return True

    def feed(self, piece: str) -> List[Action]:
        self._text += piece
        if self._off or not (self._begun or self._begin()):
            return []
        found: List[Action] = []
        while not self._off:
            self._text = self._text.lstrip(" \t\r\n,[")
            if not self._text.startswith("{"):
                self._off = bool(self._text)
                break
            try:
                obj, end = json.JSONDecoder().raw_decode(self._text)
            except ValueError:
                break  # 还没写完
            one = translate_sequence([obj])[0] if "action" in obj and "input" not in obj else []
            if len(one) != 1:
                self._off = True
                break
            found += one
            self._text = self._text[end:]
        self.count += len(found)
        return found


class Thought:
    """``ask(sink)`` 去问模型,返回整段里的全部动作;:meth:`next` 一个个拿,没有了是 None。"""

    def __init__(self, ask: Callable[[TokenStream], Awaitable[List[Action]]]) -> None:
        self.taken = 0
        self._ready: Deque[Action] = deque()
        self._more = asyncio.Event()
        self._void = False
        self._written = _Written()
        self._task = asyncio.ensure_future(self._think(ask))
        self._task.add_done_callback(self._finished)

    async def _think(self, ask: Callable[[TokenStream], Awaitable[List[Action]]]) -> None:
        whole = await ask(TokenStream(self._feed, self._start_again))
        if not self._void:
            self._ready.extend(whole[self._written.count :])

    def _finished(self, task: "asyncio.Task[None]") -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("computer_use:模型这一段没想完: %s", task.exception())
        self._more.set()

    def _feed(self, piece: str) -> None:
        if not self._void and (done := self._written.feed(piece)):
            self._ready.extend(done)
            self._more.set()

    def _start_again(self) -> None:
        self._ready.clear()
        self._written = _Written()
        self._void = self._void or self.taken > 0
        self._more.set()

    async def next(self) -> Optional[Action]:
        while not self._ready:
            if self._void or self._task.done():
                return None
            self._more.clear()
            await self._more.wait()
        self.taken += 1
        return self._ready.popleft()

    def drop(self) -> None:
        """后面的不要了;还在写就别写了。"""
        self._ready.clear()
        self._task.cancel()


class Headway:
    """``news(a, b)``:两眼之间有多少新东西 —— 0 一样,1 只变了一点点,2 变了(:func:`core.perception.screen_now.news`)。

    只变了一点点的说不准(一页页长得一样、只有页码在变;或者只是钟走了一格):不算原地踏步,也不算往前走了。
    """

    def __init__(self, news: Callable[[Any, Any], int]) -> None:
        self._news = news
        self._seen: Deque[Any] = deque(maxlen=_REMEMBER)
        self.idle = 0  # 连着几次动手之后没有新东西
        self.after = ""  # 最近一次动手的结果:空 = 有新东西
        self.stood = False  # 这一眼跟上一眼一样
        self._before = 0  # 最近一次动手之前,idle 是几
        self._firsts: List[str] = []  # 这几次各是从什么动作开始的

    def look(self, picture: Any, acted: bool) -> None:
        """又看了一眼。``acted``:上一眼之后动过手;没有的话,看到的新东西是上次动手慢半拍的结果(先出来的是「加载中」)。"""
        self.stood = stood = bool(self._seen) and self._news(self._seen[-1], picture) == 0
        new = 0 if stood else min((self._news(p, picture) for p in self._seen), default=2)
        if stood:
            self._seen.pop()
        self._seen.append(picture)
        if acted:
            self._before = self.idle
        if new > 1:
            self.reset()
        elif new:
            self.idle, self.after = self._before, ""
        elif acted:
            self.idle += 1
            self.after = "画面没变" if stood else "画面又回到了之前的样子"

    def reset(self) -> None:
        self.idle = self._before = 0
        self.after = ""
        self._firsts.clear()

    def starts_with(self, action: str) -> bool:
        """这一眼从 ``action`` 做起;连着两次这么做都没用、还要再来一遍,返回 False。"""
        again = self._firsts[-2:] == [action, action] and self.idle >= 2 and not action.startswith("wait:")
        self._firsts.append(action)
        return not again

    @property
    def stuck(self) -> bool:
        only_waited = all(a.startswith("wait:") for a in self._firsts)
        return self.idle >= (WAITED_IN_VAIN if only_waited else NOWHERE)

    def advice(self) -> str:
        if self.idle < TELL_IT:
            return ""
        return (
            f"\n\n注意:最近 {self.idle} 次动手之后都没有出现新的画面,照原来的做法走不通。"
            "先想想为什么,换一个办法(换个入口、用快捷键、先关掉挡着的窗口);确实做不到就 fail 并说明卡在哪儿。"
        )


__all__ = ["Headway", "Thought"]
