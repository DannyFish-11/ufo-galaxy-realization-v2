"""core/voice_duplex_transcript.py — 实时语音里,对面不给「人说了什么」的文字时,自己听写

有的实时服务只管听和答,不把人那句话写成文字发回来(MiniCPM-o 本来就没有;阶跃没有可核实的字段,
所以不去要)。没有这份文字,这句话就进不了共享的上下文,旁听的智能体也接不到活。

所以留着刚上传的那一段声音,人说完一句就用本机的听写引擎转出来,当作对面给的一样往下传。
对面其实会给的(自建服务各不相同),第一次收到就停下自己这一份,以对面的为准。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

from core.voice_duplex_adapters import DuplexEvent, DuplexEventType

logger = logging.getLogger("Galaxy.VoiceDuplex")

_KEEP_S = 30.0
#: 服务端判出「开口」时人已经说了一小会儿,往前多取一点,免得丢第一个字。
_LEAD_S = 0.8

_FROM_SERVER = (DuplexEventType.PARTIAL_TRANSCRIPT, DuplexEventType.FINAL_TRANSCRIPT)


class OwnEars:
    def __init__(self, sample_rate: int, emit: Callable[[DuplexEvent], Awaitable[None]]) -> None:
        self._bytes_per_s = sample_rate * 2
        self._rate = sample_rate
        self._emit = emit
        self._heard = bytearray()
        self._before = 0  # 已经丢掉的字节数:位置一律从会话开头算起
        self._from: Optional[int] = None
        self._line: Optional[asyncio.Task] = None  # 一句接一句转,次序不乱
        self._given = False  # 刚说完的那一句,自己已经给过文字了
        self._repeated = False  # 对面正在补的,就是自己已经给过的那一句
        self.off = False

    def hear(self, pcm16: bytes) -> None:
        if self.off:
            return
        self._heard += pcm16
        extra = len(self._heard) - int(_KEEP_S * self._bytes_per_s)
        if extra > 0:
            extra += extra % 2
            del self._heard[:extra]
            self._before += extra

    def keep(self, ev: DuplexEvent) -> bool:
        """看一眼对面来的事件。返回 False = 这一条是重复的(同一句自己已经给过了)。"""
        if ev.type in _FROM_SERVER:
            if not self.off:
                self._repeated = self._given
                self.close()
            repeated = self._repeated
            if ev.type is DuplexEventType.FINAL_TRANSCRIPT:
                self._repeated = False
            return not repeated
        if self.off:
            return True
        if ev.type is DuplexEventType.USER_SPEECH_STARTED:
            self._from = max(self._before, self._before + len(self._heard) - int(_LEAD_S * self._rate) * 2)
        elif ev.type is DuplexEventType.USER_SPEECH_STOPPED and self._from is not None:
            said = bytes(self._heard[max(0, self._from - self._before) :])
            self._from = None
            self._given = False
            self._line = asyncio.ensure_future(self._write_down(said, self._line))
        return True

    async def _write_down(self, pcm16: bytes, previous: Optional[asyncio.Task]) -> None:
        from core.modality_bridge import transcribe_quickly

        if previous is not None:
            await asyncio.wait([previous])
        text = await asyncio.to_thread(transcribe_quickly, pcm16, self._rate)
        if text is None or self.off:  # 听写引擎还没准备好:这一句没有文字,和从前一样
            return
        self._given = True
        await self._emit(DuplexEvent(DuplexEventType.FINAL_TRANSCRIPT, text=text))

    def close(self) -> None:
        self.off = True
        self._heard.clear()
        if self._line is not None:
            self._line.cancel()
