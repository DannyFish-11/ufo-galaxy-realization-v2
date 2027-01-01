"""core/voice_omni_talk.py — 本机的 MiniCPM-o 5.5 实时对话:听、看、说由它自己来

引擎(``core.omni_engine``)的 ``/backend`` 用自己的一套帧,和云端那几家都不一样:

* 上行一秒一份:这一秒的声音,画面变了就带上一张。它每收一份就决定这一秒是接着听还是开口;
* 它不说「人开口了 / 说完了」,也不给人那句话的文字 —— 这两样在这里补上(本机语音检测 + ``OwnEars``),
  插话、字幕、旁听干活的智能体才照旧能用;
* 它有两种开法(``core.omni_engine``),这台机器用哪种由测速定:

  - **自己会交事**(:class:`AgentTalkAdapter`):每秒除了「说」还有一格「不出声的」,说着话就把事交给智能体
    (``core.voice_call_agent`` 的那几个工具);智能体做完了、要问他什么,也直接交给它,由它用自己的声音说;
  - **只听、看、说**(:class:`OmniTalkAdapter`):省力一些,可是除了声音和画面什么都不收。「后台做完了,告诉他」
    由本机的快档模型组织好、语音合成念出来(:class:`~core.voice_local_talk.LocalTalk` 现成的那半边),
    念的时候让它只听不说。

跟不上(一份还没算完,后面又攒了好几份)就停用它,实时对话自动换回本机拼的那套。
"""

from __future__ import annotations

import base64
import functools
import io
import logging
import math
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from core import omni_engine
from core.voice_duplex_adapters import DuplexEvent, DuplexEventType, ProtocolAdapter, _tool_args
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
    image_edge = 640  # 引擎每张只取 448×448 那么多像素,再大也是白传
    transcribes_user = False
    confirm_s = 60.0  # 说明要先算进去才回话,专家在内存里时要好几秒

    def __init__(self) -> None:
        self.sent: Dict[int, float] = {}  # 送出去还没算完的:第几份 → 什么时候送的
        self.count = 0
        self.skip_through: float = 0  # 到第几份为止的都不要了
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
        return self._sound(msg) if what == "audio" else []

    def _sound(self, msg: Dict[str, Any]) -> List[DuplexEvent]:
        if not msg.get("audio"):
            return []
        self._speaking = self._sounded = True
        return [DuplexEvent(DuplexEventType.ASSISTANT_AUDIO_DELTA, audio_b64=_as_pcm16(msg["audio"]))]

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


class AgentTalkAdapter(OmniTalkAdapter):
    """同一个 ``/backend``,它自己会交事的那种会话(引擎叫 FC):帧的名字不一样,下行按「第几份」(从 0 数)认。

    和上面那种比,有三处不同:每一份都必须带一张画面;没法逼它「这一秒只听」,叫停靠这边不要它那一句剩下的;
    窗口满了它不会自己滚,要在开场时说好用哪种滚法,不然聊几分钟就断。
    """

    supports_tools = True

    def __init__(self, tool_tokens: int = omni_engine.TOOL_TOKENS) -> None:
        super().__init__()
        self.tool_tokens = tool_tokens
        self.wrote: Deque[Tuple[int, float]] = deque(maxlen=600)  # 每一份:写了几个不出声的字、算了多久(毫秒)
        self._seen = b""  # 最近一张画面
        self._midway = False  # 这一句说到一半:后面几份还会接着说

    def hush(self) -> None:
        super().hush()
        if self._midway:
            self.skip_through = math.inf

    def session_update(self, cfg: DuplexSessionConfig) -> Dict[str, Any]:
        rules = f"{cfg.instructions}\n你每秒看到一张画面;全黑就是现在没有画面给你,不用提。".strip()
        system: Dict[str, Any] = {"segments": [{"kind": "text", "text": rules}]}
        if cfg.tools:
            system["tools"] = [{"type": "function", "function": dict(t)} for t in cfg.tools]
        config = {
            "sliding_window_mode": "kv_surgery",
            "non_spoken_budget_while_listening": self.tool_tokens,
            "non_spoken_budget_while_speaking": max(1, self.tool_tokens // 2),
        }
        init = {"mode": "full_duplex", "use_tts": True, "fc_duplex": True, "input_mode": "omni"}
        return {"type": "session.init", "payload": {**init, "system": system, "config": config}}

    def unit_frame(self, samples: Any, picture: Optional[bytes], *, only_listen: bool) -> Dict[str, Any]:
        self._seen = picture or self._seen or _black()
        return super().unit_frame(samples, self._seen, only_listen=only_listen)

    def tool_result_frames(self, call_id: str, name: str, output: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [{"type": "input.tool_result", "tool_call_id": call_id, "content": output}]

    def note_frames(self, text: str) -> List[Dict[str, Any]]:
        return [{"type": "input.standalone_event", "content": text, "event_id": uuid.uuid4().hex[:8]}]

    def text_frame(self, text: str) -> List[Dict[str, Any]]:
        return self.note_frames(f"他刚打字说:{text}")

    def decode_all(self, msg: Dict[str, Any]) -> List[DuplexEvent]:
        kind = str(msg.get("type") or "")
        if not kind.startswith("response."):
            return super().decode_all(msg)
        unit = int(msg.get("unit_index") or 0) + 1
        if kind == "response.unit.committed":
            self._finished(unit)
        elif kind == "response.unit.metrics":
            self.wrote.append((int(msg.get("non_spoken_steps") or 0), float(msg.get("generate_ms") or 0)))
        elif kind == "response.tool_call.done":
            call = msg.get("call") or {}  # 它写坏了就没有这一项:照样往下给,回它一句没有这个工具
            return [
                DuplexEvent(
                    DuplexEventType.TOOL_CALL,
                    tool_call_id=str(msg.get("tool_call_id") or ""),
                    tool_name=str(call.get("name") or ""),
                    tool_args=_tool_args(call.get("arguments")),
                )
            ]
        elif kind == "response.spoken.end":
            self._midway = msg.get("reason") not in ("listen", "turn_eos")
            if unit <= self.skip_through:  # 叫停的那一句:说到头了才算完,没到头后面几份也不要
                self.skip_through = math.inf if self._midway else unit
            if msg.get("reason") == "listen":
                return self._maybe_over()
        elif kind == "response.spoken.delta" and unit > self.skip_through:
            words = "".join(str(s.get("text") or "") for s in msg.get("steps") or [] if s.get("kind") == "text")
            if not words:
                return self._sound(msg)
            self._speaking = True
            return [DuplexEvent(DuplexEventType.ASSISTANT_TEXT_DELTA, text=words)]
        return []


@functools.lru_cache(maxsize=1)
def _black() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (448, 252)).save(out, "JPEG")
    return out.getvalue()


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
    """一场由 5.5 自己听、看、说的对话。插进来的话它收得了就给它,收不了由 :class:`LocalTalk` 那半边来想、来念。"""

    def __init__(self, config: DuplexSessionConfig) -> None:
        # 不进 provider 那张表:面板上没有它这一项,选 B 档、引擎开着就是它
        tokens = omni_engine.tool_tokens()
        super().__init__(config, AgentTalkAdapter(tokens) if tokens else OmniTalkAdapter())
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

    async def send_note(self, text: str) -> bool:
        if self.supports_tools:
            return await DuplexSession.send_note(self, text)
        return await super().send_note(text)

    async def send_text(self, text: str) -> bool:
        if self.supports_tools:
            return await DuplexSession.send_text(self, text)
        if text and self._connected:
            self.adapter.hush()
        return await super().send_text(text)

    async def interrupt(self, answer: Optional[int] = None) -> bool:
        if self.responding and answer in (None, self.answers):
            self.adapter.hush()
            self._hushed = True
        return await super().interrupt(answer)


__all__ = ["AgentTalkAdapter", "OmniTalk", "OmniTalkAdapter", "TOO_FAR_BEHIND", "UNIT_S", "omni_config"]
