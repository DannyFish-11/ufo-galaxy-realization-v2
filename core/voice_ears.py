"""core/voice_ears.py — 此刻在不在听他说话,听到了什么

面板上那颗话筒键(或者空格)按一下就开始听、再按一下就不听了。他要能看出来它真的听见了:声音进来了键会动,
说的字边说边出来。开没开只记在一个地方 —— ``GALAXY_VOICE``,设置页里改的也是它,改了当场生效。

* **关**:麦克风放开,不再把听到的当成对它说的话。正说着的那句照样听写、照样回答:说完就按,是很自然的用法;
  它手上的事、正在说的话都不受影响。
* **开**:语音还没起来过(启动时关着、听写模型那时没下好)就现在起。
* **边说边出字**:用本机已经就绪的听写引擎,隔一会儿听一遍说到这儿的半句。隔多久看这台电脑听写得多快,
  太慢就不出半句了,只出整句。对话用哪条路(一问一答、本机实时、云端实时)都一样。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

logger = logging.getLogger("Galaxy.VoiceEars")

#: 打开这么久(秒)一点声音都没进来 —— 连底噪都没有 —— 就说出来。
_DEAD_AFTER_S = 4.0
_DEAD_RMS = 1e-5
#: 话筒键上那几格:均方根到多少算第几格。
_STEPS = (0.003, 0.01, 0.025, 0.06)
#: 半句至少隔这么久(秒)出一次;听写一次用了多久,就至少隔它的几倍。比这还慢(秒)的电脑不出半句。
_GLIMPSE_S, _GLIMPSE_COST, _TOO_SLOW_S = 0.8, 3.0, 1.5
#: 一句说完了,等整句的字最多这么久(秒)。
_WRITING_S = 4.0

#: 正在跑的那条语音回路(``core.voice_loop.VoiceLoop``)。
_loop: Any = None
#: 语音还没起来时怎么起:返回(起来了没有, 没起来是为什么)。启动器交进来的。
starter: Optional[Callable[[], Awaitable[Tuple[bool, str]]]] = None

_turning: Optional[asyncio.Lock] = None
_tasks: set = set()


def wanted() -> bool:
    """他要不要它听。唯一的记录。"""
    return os.environ.get("GALAXY_VOICE", "1").strip().lower() not in ("0", "false", "no", "off")


def paused() -> bool:
    """他按了「暂停感知」:那时麦克风也不听。"""
    try:
        from core.perception.desktop_perception_store import get_desktop_perception_store

        return bool(get_desktop_perception_store().paused)
    except Exception as exc:  # noqa: BLE001
        logger.debug("读不到感知有没有暂停: %s", exc)
        return False


class _Hearing:
    """听到哪儿了。``phase``:off 没在听 / opening 正在打开 / quiet 在听 / hearing 有人在说 / writing 说完了在写成字 /
    dead 开着但一点声音都没有 / paused 感知暂停着。"""

    def __init__(self) -> None:
        self.phase = "off"
        self.level = 0
        self.words = ""
        self.why = ""
        self._sent: Dict[str, Any] = {}
        self._fresh()

    def _fresh(self) -> None:
        from core.multimodal.utterance import UtteranceCutter

        self._cutter = UtteranceCutter()
        self._heard_s = 0.0
        self._loudest = 0.0
        self._next_glimpse_s = _GLIMPSE_S
        self._glimpsing = False
        self._too_slow = False
        self._said_until = 0.0

    def view(self) -> Dict[str, Any]:
        on = self.phase != "off"
        return {"on": on, "phase": self.phase, "level": self.level, "words": self.words, "why": self.why}

    def show(self, phase: str, *, words: Optional[str] = None, why: str = "") -> None:
        self.phase, self.why = phase, why
        if words is not None:
            self.words = words
        now = self.view()
        if now == self._sent:
            return
        self._sent = now
        from core.lumiv_websocket_bridge import emit_frame

        emit_frame("hearing", now)

    # ── 声音一块块进来 ────────────────────────────────────────────────────

    def feed(self, samples: Any, sample_rate: int, speaking: bool, rms: float) -> None:
        self._heard_s += len(samples) / sample_rate
        self._loudest = max(self._loudest, rms)
        self.level = sum(rms >= step for step in _STEPS)
        if self._loudest < _DEAD_RMS:
            if self._heard_s >= _DEAD_AFTER_S:
                self.show("dead")
            return
        nth = self._cutter.nth
        whole = self._cutter.feed(samples, sample_rate, speaking)
        if self._cutter.nth != nth:
            self._next_glimpse_s = _GLIMPSE_S
            self.show("hearing", words="")
        elif whole is not None:
            self._said_until = time.monotonic() + _WRITING_S
            self.show("writing")
        elif self._cutter.samples_so_far:
            self.show("hearing")
            self._glimpse(sample_rate)
        elif self.phase != "writing" or time.monotonic() > self._said_until:
            self.show("quiet", words="")

    def _glimpse(self, sample_rate: int) -> None:
        said_s = self._cutter.samples_so_far / sample_rate
        if self._glimpsing or self._too_slow or said_s < self._next_glimpse_s:
            return
        from core.modality_bridge import asr_state

        if asr_state() != "ready":  # 引擎没在这台电脑上用着(云端、全模态):不为这几个字去加载它
            return
        self._glimpsing = True
        _keep(self._write_so_far(self._cutter.so_far(), sample_rate, self._cutter.nth, said_s))

    async def _write_so_far(self, samples: Any, sample_rate: int, nth: int, said_s: float) -> None:
        from core.modality_bridge import transcribe_quickly
        from core.voice_duplex_session import pcm16_from_float
        from core.voice_echo_guard import VERDICT_SELF_ECHO, classify_asr_text

        began = time.monotonic()
        try:
            text = await asyncio.to_thread(lambda: transcribe_quickly(pcm16_from_float(samples), sample_rate) or "")
        finally:
            self._glimpsing = False
        took = time.monotonic() - began
        self._too_slow = took > _TOO_SLOW_S
        self._next_glimpse_s = said_s + max(_GLIMPSE_S, took * _GLIMPSE_COST)
        if nth != self._cutter.nth or self.phase not in ("hearing", "writing"):
            return
        if text and classify_asr_text(text)[0] != VERDICT_SELF_ECHO:  # 它自己的声音绕回来的不算
            self.show(self.phase, words=text)


_now = _Hearing()


def _keep(coro: Any) -> "asyncio.Task":
    task = asyncio.ensure_future(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def view() -> Dict[str, Any]:
    """此刻的样子,给刚连上的面板。"""
    return _now.view()


def feed(samples: Any, sample_rate: int, speaking: bool, rms: float) -> None:
    """麦克风来了一块声音。看样子的,坏了不能挡住听。"""
    try:
        _now.feed(samples, sample_rate, speaking, rms)
    except Exception as exc:  # noqa: BLE001
        logger.debug("听到哪儿了没算出来: %s", exc)


def set_paused() -> None:
    if _now.phase != "paused":
        _now.level = 0
        _now.show("paused", words="")


def opened(loop: Any, available: bool = True) -> None:
    """语音回路起来了。麦克风开没开看 ``wanted()``。"""
    global _loop
    _loop = loop
    _now._fresh()
    if not wanted():
        return closed()
    if not available:
        return _now.show("dead", words="", why="这台电脑上没有能用的麦克风")
    _now.show("opening", words="")
    asyncio.get_running_loop().call_later(_DEAD_AFTER_S, _still_nothing, _now._cutter)


def _still_nothing(cutter: Any) -> None:
    if _now.phase == "opening" and _now._cutter is cutter:
        _now.show("dead", why="麦克风没打开,看看是不是被禁用、拔掉了")


def closed(why: str = "") -> None:
    _now.level = 0
    _now._fresh()
    _now.show("off", words="", why=why)


async def follow_switch() -> None:
    """``GALAXY_VOICE`` 刚改过:照新的来。连着按几下,按最后一下算。"""
    global _turning
    if wanted() and _now.phase == "off":
        _now.show("opening")
    elif not wanted():
        closed()
    _turning = _turning or asyncio.Lock()
    async with _turning:
        on = wanted()
        if _loop is not None and _loop.running:
            await _loop.listen(on)
        elif on and starter is not None:
            ok, why = await starter()
            if not ok:
                closed(why or "语音没起来")
        elif on:
            closed("语音没起来")
