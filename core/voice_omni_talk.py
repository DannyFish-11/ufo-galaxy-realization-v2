"""core/voice_omni_talk.py — 本机的 MiniCPM-o 5.5 实时对话:听、看、说由它自己来

引擎(``core.omni_engine``)的 ``/backend`` 用自己的一套帧,和云端那几家都不一样:

* 上行一秒一份:这一秒的声音,画面变了就带上一张。它每收一份就决定这一秒是接着听还是开口;
* 它不说「人开口了 / 说完了」,也不给人那句话的文字 —— 这两样在这里补上(本机语音检测 + ``OwnEars``),
  插话、字幕、旁听干活的智能体才照旧能用;
* 除了声音和画面它什么都不收。所以「后台做完了,告诉他」这种要它开口的话送不进去,由本机的快档模型组织好、
  语音合成念出来(:class:`~core.voice_local_talk.LocalTalk` 现成的那半边),念的时候让它只听不说。

跟不上(一份还没算完,后面又攒了好几份)就停用它,实时对话自动换回本机拼的那套。
"""

from __future__ import annotations

import base64
import logging
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional

from core import omni_engine
from core.voice_duplex_adapters import DuplexEvent, DuplexEventType, ProtocolAdapter
from core.voice_duplex_session import DuplexSession, DuplexSessionConfig, pcm16_from_float
from core.voice_local_talk import _FRAME_S, LocalTalk

logger = logging.getLogger("Galaxy.VoiceOmniTalk")

#: 它按一秒一份算。
UNIT_S = 1.0
#: 停顿这么多块(一块 0.1 秒;语音检测自己已经等过 0.3 秒)才算这句说完。
_PAUSE_FRAMES = 3
#: 攒了这么多份还没算完就是跟不上:再等下去,它答的是好几秒前的话。
TOO_FAR_BEHIND = 5


class OmniTalkAdapter(ProtocolAdapter):
    """``/backend`` 的帧。下行按「第几份」认:叫停之前送出去的那几份,后到的字和声音一律不要。"""

    name = "omni_talk"
    input_rate = 16000
    output_rate = 24000
    image_edge = 1024
    transcribes_user = False
    confirm_s = 60.0  # 说明要先算进去才回话,专家在内存里时要好几秒

    def __init__(self) -> None:
        self.sent: Dict[int, float] = {}  # 送出去还没算完的:第几份 → 什么时候送的
        self.count = 0
        self.skip_through = 0  # 到第几份为止的都不要了
        self.took: Deque[float] = deque(maxlen=600)  # 每一份从送出到算完用了多久(秒)
        self._speaking = False
        self._sounded = False  # 上次说「我在听」之后还来过声音

    def headers(self, cfg: DuplexSessionConfig) -> Dict[str, str]:
        return {}

    def session_update(self, cfg: DuplexSessionConfig) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"mode": "full_duplex", "use_tts": True}
        if cfg.instructions:
            payload["instructions"] = cfg.instructions
        return {"type": "session.init", "payload": payload}

    def unit_frame(self, samples: Any, picture: Optional[bytes], *, only_listen: bool) -> Dict[str, Any]:
        """一秒的声音(浮点,16 kHz 单声道)和这一秒的画面。"""
        import numpy as np

        self.count += 1
        self.sent[self.count] = time.monotonic()
        sound = base64.b64encode(np.asarray(samples, dtype="<f4").tobytes()).decode("ascii")
        unit: Dict[str, Any] = {"audio": sound, "input_id": str(self.count), "force_listen": only_listen}
        if picture:
            unit["video_frames"] = [base64.b64encode(picture).decode("ascii")]
        return {"type": "input.append", "input": unit}

    def video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> Optional[Dict[str, Any]]:
        return {"type": "picture"}  # 收画面,跟着下一份声音走

    def hush(self) -> None:
        self.skip_through = self.count
        self._speaking = self._sounded = False

    def decode_all(self, msg: Dict[str, Any]) -> List[DuplexEvent]:
        kind = str(msg.get("type") or "")
        if kind == "session.created":
            return [DuplexEvent(DuplexEventType.SESSION_OPEN)]  # 不带原始帧:它这一条就是「说明我认了」
        if kind == "session.closed":
            why = (msg.get("diagnostic") or {}).get("message") or ""
            return [DuplexEvent(DuplexEventType.ERROR, error=f"{msg.get('reason') or 'closed'} {why}".strip(), raw=msg)]
        unit = int(msg.get("input_id") or self.count)
        if kind == "response.done":
            self._finished(unit)
            return []  # 只是这一秒说完了,不是整段
        if kind != "response.output.delta":
            return []
        what = msg.get("kind")
        if what == "listen":
            self._finished(unit)
            return self._maybe_over()
        if unit <= self.skip_through:
            return []
        if what == "text" and msg.get("text"):
            self._speaking = True
            return [DuplexEvent(DuplexEventType.ASSISTANT_TEXT_DELTA, text=str(msg["text"]))]
        if what == "audio" and msg.get("audio"):
            self._speaking = self._sounded = True
            return [DuplexEvent(DuplexEventType.ASSISTANT_AUDIO_DELTA, audio_b64=_as_pcm16(msg["audio"]))]
        return []

    def _finished(self, unit: int) -> None:
        since = self.sent.pop(unit, None)
        if since is not None:
            self.took.append(time.monotonic() - since)

    def _maybe_over(self) -> List[DuplexEvent]:
        """它又在听了。声音比字晚到:这一秒里还来过声音,就等下一秒再看是不是真说完了。"""
        if self._sounded or not self._speaking:
            self._sounded = False
            return []
        self._speaking = False
        return [DuplexEvent(DuplexEventType.RESPONSE_DONE)]


def _as_pcm16(float32_b64: str) -> str:
    import numpy as np

    samples = np.frombuffer(base64.b64decode(float32_b64), dtype="<f4")
    return base64.b64encode(pcm16_from_float(samples)).decode("ascii")


def omni_config() -> Optional[DuplexSessionConfig]:
    """5.5 载好了就给出怎么连它;没有就是 None。"""
    url = omni_engine.talk_url()
    return (
        DuplexSessionConfig(url=url, api_key="", model=omni_engine.TAG, voice="", provider=OmniTalkAdapter.name)
        if url
        else None
    )


class OmniTalk(LocalTalk):
    """一场由 5.5 自己听、看、说的对话。插进来的话由 :class:`LocalTalk` 那半边来想、来念。"""

    def __init__(self, config: DuplexSessionConfig) -> None:
        # 不进 provider 那张表:面板上没有它这一项,选 B 档、引擎开着就是它
        super().__init__(config, OmniTalkAdapter())
        self._unit: List[Any] = []  # 正在攒的这一秒
        self._picture: Optional[bytes] = None  # 还没给它看的那一张
        self._talking = False  # 人正在说
        self._pause = 0
        self._hushed = False  # 叫停了:人说完之前只听不说

    async def connect(self) -> bool:
        return await DuplexSession.connect(self)

    async def _emit(self, ev: DuplexEvent) -> None:
        """两边说的话记在同一份里:由本机开口的时候,才知道刚才聊到哪了。"""
        if ev.type is DuplexEventType.FINAL_TRANSCRIPT and ev.text:
            self._remember("user", ev.text)
        elif ev.type is DuplexEventType.ASSISTANT_TEXT_DELTA and self._reply is None:
            self._spoken.append(ev.text)
        elif ev.type is DuplexEventType.RESPONSE_DONE and self._spoken:
            self._remember("assistant", "".join(self._spoken))
            self._spoken = []
        await super()._emit(ev)

    # ── 听、看 ────────────────────────────────────────────────────────────

    async def send_audio(self, pcm16: bytes) -> bool:
        if self._ears is not None:
            self._ears.hear(pcm16)
        return await super().send_audio(pcm16)

    async def _hear(self, frame: Any) -> None:
        await self._notice(self._vad.process_frame(frame).is_speaking)
        self._unit.append(frame)
        if len(self._unit) * _FRAME_S >= UNIT_S:
            await self._send_unit()

    async def _notice(self, speaking: bool) -> None:
        """人开口了、说完了。"""
        self._pause = 0 if speaking else self._pause + 1
        if speaking == self._talking or not speaking and self._pause < _PAUSE_FRAMES:
            return
        self._talking = speaking
        ev = DuplexEvent(DuplexEventType.USER_SPEECH_STARTED if speaking else DuplexEventType.USER_SPEECH_STOPPED)
        self._keep(ev)
        if self._ears is not None:
            self._ears.keep(ev)
        await self._emit(ev)

    async def _send_unit(self) -> None:
        import numpy as np

        if len(self.adapter.sent) >= TOO_FAR_BEHIND:
            self.last_error = "跟不上说话的速度"
            omni_engine.give_up(self.last_error)
            self._reader.cancel()  # 当场算断开,不等引擎收尾:对话马上接到本机拼的那套上
            return
        picture, self._picture = self._picture, None
        quiet = self._hushed or self._reply is not None  # 本机正在替它开口,它也只听
        frame = self.adapter.unit_frame(np.concatenate(self._unit), picture, only_listen=quiet)
        self._unit = []
        if not self._talking:
            self._hushed = False
        await self._send_json(frame)

    async def send_video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> bool:
        self._picture = jpeg or self._picture
        return await super().send_video_frame(jpeg, mime)

    # ── 说 ────────────────────────────────────────────────────────────────

    async def send_text(self, text: str) -> bool:
        if text and self._connected:
            self.adapter.hush()
        return await super().send_text(text)

    async def interrupt(self, answer: Optional[int] = None) -> bool:
        if self.responding and answer in (None, self.answers):
            self.adapter.hush()
            self._hushed = True
        return await super().interrupt(answer)


__all__ = ["OmniTalk", "OmniTalkAdapter", "TOO_FAR_BEHIND", "UNIT_S", "omni_config"]
