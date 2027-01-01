"""录音和放音的底层库 PortAudio 不能两条线程同时进去:找设备、开流、停流、关流,一次只许一件。

它的文档写明「NOT thread safe」。以前开麦克风的同时在另一条线程上开系统播放声的回录(消回声要用),两边一起进
PortAudio;撞上了是原生代码里崩,没有 Python 异常,整个后端就没了。流开好以后的回调是它自己的线程,不用管。
"""

from __future__ import annotations

import functools
import threading
import weakref
from typing import Any, Callable, TypeVar

_one_at_a_time = threading.RLock()

F = TypeVar("F", bound=Callable[..., Any])


def alone(func: F) -> F:
    """这个函数要进 PortAudio:等别人出来再进。会等,别在事件循环上叫。"""

    @functools.wraps(func)
    def one(*args: Any, **kwargs: Any) -> Any:
        with _one_at_a_time:
            return func(*args, **kwargs)

    return one  # type: ignore[return-value]


_streams: "weakref.WeakSet[Any]" = weakref.WeakSet()


def opened(stream: Any) -> Any:
    """记下经 ``sounddevice`` 开的这条流,:func:`look_again` 要知道还有没有人在用。"""
    _streams.add(stream)
    return stream


@alone
def look_again(sd: Any) -> bool:
    """重新数一遍有哪些声音设备。PortAudio 只在启动时数一次,后来插上的它不知道。

    重数会关掉所有开着的流,所以还有别的流在用就不重数,返回 ``False``。
    """
    if any(not getattr(s, "closed", False) for s in _streams):
        return False
    sd._terminate()
    sd._initialize()
    return True


__all__ = ["alone", "look_again", "opened"]
