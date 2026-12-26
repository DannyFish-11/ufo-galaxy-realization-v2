"""core/multimodal/utterance.py — 从连续的麦克风声音里切出完整的一句话

语音检测要连着听到几块声音才认定「在说话」,认定时开头已经过去了;一句话中间也会停顿。所以:

* 认定开口时,把前面一小段也算进来,第一个字不丢;
* 开口之后每一块都留着(不只是有声的那些),停顿和轻声都在原位;
* 安静够久才算说完,想一下再接着说仍是同一句;
* 一直不停,到听写模型一次能听的长度就先交出去。
"""

from __future__ import annotations

from collections import deque
from typing import Any, Deque, List, Optional

_LEAD_S = 0.5
#: 语音检测自己会再多撑 0.3 秒才说「没声音了」,加起来约 0.8 秒的安静算说完。
_END_S = 0.5
#: Whisper 一次听 30 秒。
_LONGEST_S = 28.0


class UtteranceCutter:
    def __init__(self) -> None:
        self._before: Deque[Any] = deque()
        self._said: List[Any] = []
        self._quiet_s = 0.0
        self.nth = 0  # 第几句

    @property
    def samples_so_far(self) -> int:
        return sum(len(b) for b in self._said)

    def so_far(self) -> Any:
        """这句话到目前为止的声音(还没说完)。"""
        import numpy as np

        return np.concatenate(self._said)

    def forget(self, nth: int) -> None:
        """第 ``nth`` 句不要了(是它自己的声音绕回来的)。已经换成下一句了就不动。"""
        if nth == self.nth:
            self._said = []

    def feed(self, samples: Any, sample_rate: int, speaking: bool) -> Optional[Any]:
        """喂一块声音;一句话说完时返回整句,否则 None。"""
        if not self._said:
            self._before.append(samples)
            if not speaking:
                while sum(len(b) for b in self._before) > _LEAD_S * sample_rate:
                    self._before.popleft()
                return None
            self._said, self._quiet_s = list(self._before), 0.0
            self._before.clear()
            self.nth += 1
            return None
        self._said.append(samples)
        self._quiet_s = 0.0 if speaking else self._quiet_s + len(samples) / sample_rate
        if self._quiet_s < _END_S and self.samples_so_far < _LONGEST_S * sample_rate:
            return None
        whole = self.so_far()
        self._said = []
        return whole
