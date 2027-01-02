"""core/voice_local_talk.py — 本机自己拼出来的实时对话:不用显卡、不按分钟计费

边听边说,原来只有两条路:本机跑一个全模态大模型(要大显存),或者云端实时接口(按量计费)。两条都没有时,
用几个开源的小件拼出同样的对话,对外和云端那几家是同一个样子(:class:`~core.voice_duplex_session.DuplexSession`),
所以插话、改口、看画面、自己开口、设备通话,全都照旧能用:

* **听**:语音检测切出一句,本机听写成字(``core.modality_bridge``,中文首选 SenseVoice);
* **想**:快档模型(``fast_response``,本地优先)边想边出字。要办的事不归它 —— 智能体在旁边听着,自己接过去;
* **看**:画面留在手上,它说要看(``[看]``)才带着最近的画面再问一次。多数话不用看,每句都带图又慢又贵;
* **说**:出一句念一句(``core.speech_output`` 选好的那个引擎)。

什么时候算他说完了:一停顿就先听写。话明显没说完(「然后」「帮我把」)就多等一会儿;看着说完了就开始想。
还没出声他又接着说 —— 这次作废,两截合成一句重新答。所以可以接话接得快,又不会抢话。已经想了一会儿的不作废:
慢的机器上,他等急了再喊一声就从头想,永远答不出来;让它答完,后说的那句接着答。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import time
from collections import deque
from importlib.util import find_spec
from typing import Any, Deque, Dict, List, Optional, Tuple

from core.voice_duplex_adapters import DuplexEvent, DuplexEventType, LocalTalkAdapter
from core.voice_duplex_session import DuplexSession, DuplexSessionConfig, pcm16_from_float

logger = logging.getLogger("Galaxy.VoiceLocalTalk")

#: 不走网络;写成地址的样子,是因为别处按地址分本机和云端。
URL = "inproc://localhost/talk"

#: 语音检测按这么长(秒)一块来。
_FRAME_S = 0.1
#: 检测要连着听到几块才认定开口,把前面这么久(秒)也算进来,第一个字不丢。
_LEAD_S = 0.5
#: 开始想了这么久(秒)以内他又开口,是刚才那句没说完;再晚就是另一句了。
_SAME_BREATH_S = 3.0
#: 一口气说到这么长(秒)就先交出去听写。
_LONGEST_S = 28.0
#: 第一句短一点也先念,早点出声;头一句很长时,到了这么多字后面的第一个逗号就先念前半句。
_FIRST_LINE_CHARS = 4
_FIRST_COMMA_CHARS = 8
#: 前一句还剩这么久(秒)放完时,交出下一句。
_AHEAD_S = 0.6
#: 记着最近多少条来回。
_REMEMBER = 24

_LOOK = "[看]"
_CAN_LOOK = f"你手边有他屏幕或摄像头的最新画面。要看了才答得上来,就只回「{_LOOK}」,别的都不说;用不着看就直接答。"
#: 插进来的消息要连「怎么办」一起说:小模型只看到一条消息,会回一句「好的」就完了,结果没说出来。
_NOTE = "(系统消息,不是他说的。现在就开口,用一两句话把下面这件事说给他听(叫他「你」),内容要说出来,别只答应一声。)"
_SPOKEN = "你说的每个字都会直接念出来:只用口语短句,不用列表、标题、表情符号和 Markdown。"


def why_not() -> str:
    """这台机器上拼不拼得起来。能就是空串,不能就说缺什么。"""
    from core.modality_bridge import asr_state

    if not any(find_spec(m) for m in ("sherpa_onnx", "funasr", "faster_whisper")) or asr_state() == "failed":
        return "本机没有能用的听写引擎(pip install sherpa-onnx)"
    if not find_spec("av"):
        return "本机缺音频解码(pip install av)"
    if not any(find_spec(m) for m in ("edge_tts", "kokoro_onnx", "piper", "melo")) and os.name != "nt":
        return "本机没有能用的语音合成引擎(pip install edge-tts)"
    return ""


def local_config() -> DuplexSessionConfig:
    return DuplexSessionConfig(url=URL, api_key="", model="", voice="", provider=LocalTalkAdapter.name)


class LocalTalk(DuplexSession):
    """一场本机的实时对话。用法同 ``DuplexSession``,只是另一头不在网上。"""

    def __init__(self, config: DuplexSessionConfig, adapter: Any = None) -> None:
        super().__init__(config, adapter)
        from core.multimodal.vad import VoiceActivityDetector

        self._vad = VoiceActivityDetector(sample_rate=self.input_rate)
        self._buffer = b""
        self._before: Deque[Any] = deque(maxlen=round(_LEAD_S / _FRAME_S))
        self._said: List[Any] = []  # 正在说的这一句;空 = 没人在说
        self._over_speech = False  # 他开口时,它正说着
        self._finishing: Optional[asyncio.Task] = None  # 停顿了,正在看他是不是说完了
        self._history: List[Dict[str, str]] = []
        self._pictures: Deque[Tuple[bytes, str]] = deque(maxlen=2)
        self._reply: Optional[asyncio.Task] = None
        self._asked_at = 0.0  # 什么时候开始想的
        self._same_breath = True  # 他这次开口,是接着刚才那句说的
        self._next: List[str] = []  # 它还在想上一句时他又说的:那句答完接着答
        self._spoken: List[str] = []  # 这一段回答已经出声的几句
        self._sounds_until = 0.0  # 交出去的声音大约放到什么时候
        self._one_voice = asyncio.Lock()

    # ── 开和关 ────────────────────────────────────────────────────────────

    async def connect(self) -> bool:
        from core.modality_bridge import _get_asr
        from core.speech_output import speech_engine_ready

        if await asyncio.to_thread(_get_asr) is None:
            self.last_error = "本机的听写引擎没起来"
        elif await speech_engine_ready() is None:
            self.last_error = "没有能出声的语音引擎"
        else:
            self._connected, self._closing = True, False
            logger.info("实时对话:用本机自己拼的(听写 + 快档模型 + 语音合成),不计费")
            return True
        logger.warning("本机的实时对话没开起来: %s", self.last_error)
        return False

    async def close(self) -> None:
        for t in (self._finishing, self._reply):
            if t is not None and t is not asyncio.current_task():
                t.cancel()
        await super().close()

    async def _out(self, kind: DuplexEventType, **fields: Any) -> None:
        ev = DuplexEvent(kind, **fields)
        if self._keep(ev):
            await self._emit(ev)

    # ── 听 ────────────────────────────────────────────────────────────────

    async def send_audio(self, pcm16: bytes) -> bool:
        import numpy as np

        if not pcm16 or not self._connected:
            return False
        self.bytes_uplinked += len(pcm16)
        self._buffer += self._resample(pcm16)
        size = int(_FRAME_S * self.input_rate) * 2
        while len(self._buffer) >= size:
            frame, self._buffer = self._buffer[:size], self._buffer[size:]
            await self._hear(np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768.0)
        return True

    async def _hear(self, frame: Any) -> None:
        speaking = self._vad.process_frame(frame).is_speaking
        if not self._said:
            self._before.append(frame)
            if speaking:
                self._said = list(self._before)
                self._before.clear()
                self._over_speech = time.monotonic() < self._sounds_until
                self._same_breath = time.monotonic() - self._asked_at < _SAME_BREATH_S
                if not self._spoken and self._same_breath:  # 还在想、没出声:他没说完,这次不算
                    await self._drop_reply()
                await self._out(DuplexEventType.USER_SPEECH_STARTED)
            return
        self._said.append(frame)
        too_long = len(self._said) * _FRAME_S >= _LONGEST_S
        if speaking and not too_long:
            if self._finishing is not None:
                self._finishing.cancel()
                self._finishing = None
        elif self._finishing is None:
            self._finishing = asyncio.ensure_future(self._finish(patient=not too_long))

    async def _finish(self, *, patient: bool) -> None:
        """他停下来了:听写出来,看着说完了就接话。等的时候他又开口,这个任务会被取消。"""
        import numpy as np

        from core.modality_bridge import transcribe_quickly
        from core.voice_dialog_policy import end_of_turn_wait, looks_incomplete

        count = len(self._said)
        whole = pcm16_from_float(np.concatenate(self._said))
        text = await asyncio.to_thread(transcribe_quickly, whole, self.input_rate) or ""
        bare = text.rstrip("。.")  # 句号是听写引擎补的,不说明他说完了
        if patient and looks_incomplete(bare):
            await asyncio.sleep(end_of_turn_wait(bare))
        # 话太长先交一截的,听写这会儿他还在说:后面的接着攒
        self._said, self._finishing = [] if patient else self._said[count:], None
        await self._out(DuplexEventType.USER_SPEECH_STOPPED)
        await self._out(DuplexEventType.FINAL_TRANSCRIPT, text=text)
        if self._worth_answering(text):
            if self._reply is not None and not self._spoken and not self._same_breath:
                self._next.append(text)
                return
            await self._drop_reply()
            waiting, self._next = self._next, []
            self._remember("user", "\n".join([*waiting, text]))
            self._answer()
        elif self._reply is None and self._history and self._history[-1]["role"] == "user":
            self._answer()  # 刚才停下来等他,原来只是咳了一声

    def _worth_answering(self, text: str) -> bool:
        from core.voice_dialog_policy import BARGE_IN_BACKCHANNEL, get_dialog_policy
        from core.voice_echo_guard import VERDICT_SELF_ECHO, classify_asr_text

        if not text or classify_asr_text(text)[0] == VERDICT_SELF_ECHO:
            return False
        return not (self._over_speech and get_dialog_policy().classify_barge_in(text) == BARGE_IN_BACKCHANNEL)

    # ── 看、插进来的话 ────────────────────────────────────────────────────

    async def send_video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> bool:
        if not jpeg or not self._connected:
            return False
        self._pictures.append((jpeg, mime))
        self.frames_uplinked += 1
        return True

    async def send_text(self, text: str) -> bool:
        if not text or not self._connected:
            return False
        await self._drop_reply()
        self._remember("user", text)
        self._answer()
        return True

    async def send_note(self, text: str) -> bool:
        return await self.send_text(f"{_NOTE}\n{text}" if text else "")

    async def interrupt(self, answer: Optional[int] = None) -> bool:
        if answer is not None and answer != self.answers:
            return False  # 已经换成新的回答了
        self._sounds_until = 0.0
        self._next = []
        if not self.responding:
            return False
        await self._drop_reply()
        return True

    def _remember(self, role: str, text: str) -> None:
        if self._history and self._history[-1]["role"] == role:  # 一口气没说完的两截,是一句
            self._history[-1]["content"] += f"\n{text}"
        else:
            self._history.append({"role": role, "content": text})
            del self._history[:-_REMEMBER]
            if self._history[0]["role"] != "user":  # 有的模型要求从人的话开始
                del self._history[0]

    # ── 想和说 ────────────────────────────────────────────────────────────

    def _answer(self) -> None:
        self._asked_at = time.monotonic()
        self._reply = asyncio.ensure_future(self._speak())

    async def _drop_reply(self) -> None:
        """正在想的、正在说的这一段到此为止;已经出声的那部分照样记着。"""
        reply, self._reply = self._reply, None
        if reply is not None:
            reply.cancel()
        await self._close_answer()

    async def _close_answer(self) -> None:
        spoken, self._spoken = "".join(self._spoken), []
        if spoken:
            self._remember("assistant", spoken)
        if self.responding:
            await self._out(DuplexEventType.RESPONSE_DONE)

    async def _speak(self) -> None:
        lines: "asyncio.Queue[Optional[Tuple[str, asyncio.Task]]]" = asyncio.Queue()
        voice = asyncio.ensure_future(self._voice(lines))
        try:
            if await self._think(lines, look=False):
                await self._think(lines, look=True)
            lines.put_nowait(None)
            await voice
            await asyncio.sleep(max(0.0, self._sounds_until - time.monotonic()))  # 放完了才算说完
        except asyncio.CancelledError:
            voice.cancel()
            while not lines.empty():
                line = lines.get_nowait()
                if line is not None:
                    line[1].cancel()
            raise
        self._reply = None
        await self._close_answer()
        if self._next:
            waiting, self._next = self._next, []
            self._remember("user", "\n".join(waiting))
            self._answer()

    async def _think(self, lines: Any, *, look: bool) -> bool:
        """让快档模型答,出一句交一句去念。返回 True = 它说要先看画面。"""
        from core.llm.route_authority import get_llm_route_authority
        from core.llm_stream import TokenStream
        from core.streaming_speech import extract_speakable_prefix

        asks = bool(self._pictures) and not look
        rest, count = "", 0

        def give(text: str) -> None:
            nonlocal count
            text = text.replace("*", "").replace("#", "").replace("`", "").strip()
            if text:
                count += 1
                lines.put_nowait((text, asyncio.ensure_future(self._synth(text))))

        def feed(piece: str) -> None:
            nonlocal rest
            rest += piece
            if asks and not count and (_LOOK.startswith(rest.strip()) or rest.strip().startswith(_LOOK)):
                return  # 还看不出它是要看画面,还是在答
            whole, rest = extract_speakable_prefix(rest, min_chars=_FIRST_LINE_CHARS if not count else 6)
            for text in whole:
                give(text)
            if not count and (cut := rest.find("，", _FIRST_COMMA_CHARS) + 1):
                give(rest[:cut])
                rest = rest[cut:]

        def start_again() -> None:
            nonlocal rest
            rest = ""

        said = TokenStream(feed, start_again)
        try:
            resp = await get_llm_route_authority().chat(
                self._messages(look=look, may_ask=asks),
                task_type="fast_response",
                complexity=0.1,
                feature_context="voice_talk",
                temperature=0.6,
                max_tokens=400,
                stream=said,
            )
        except Exception as exc:  # noqa: BLE001 — 想不出来也要出一声,不能让人干等
            logger.warning("本机实时对话:模型没答上来: %s", exc)
            give("我这边没连上模型,你再说一遍。")
            return False
        if not said.total_chars:  # 这个模型不会边想边出,整段一次给
            feed(str(getattr(resp, "content", "") or ""))
        if asks and not count and rest.strip().startswith(_LOOK):
            return True
        give(rest)
        return False

    def _messages(self, *, look: bool, may_ask: bool) -> List[Dict[str, Any]]:
        rules = [self.config.instructions, _SPOKEN] + ([_CAN_LOOK] if may_ask else [])
        messages: List[Dict[str, Any]] = [{"role": "system", "content": "\n".join(r for r in rules if r)}]
        messages += [dict(m) for m in self._history]
        if look and messages[-1]["role"] == "user":
            shown = [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(p).decode()}"}}
                for p, mime in self._pictures
            ]
            messages[-1]["content"] = [{"type": "text", "text": messages[-1]["content"]}, *shown]
        return messages

    async def _synth(self, text: str) -> bytes:
        """一句话 → 声音。念不出来就是空的:字照样给出去。"""
        from core.modality_bridge import _decode_audio_to_pcm
        from core.speech_output import synthesize_to_file

        async with self._one_voice:  # 按顺序来,前一句不被后一句抢了算力
            path = await synthesize_to_file(text)
        if not path:
            return b""

        def _read() -> bytes:
            try:
                with open(path, "rb") as f:
                    pcm = _decode_audio_to_pcm(f.read(), rate=self.output_rate)
            finally:
                os.remove(path)
            return b"" if pcm is None else pcm16_from_float(pcm)

        return await asyncio.to_thread(_read)

    async def _voice(self, lines: Any) -> None:
        while (line := await lines.get()) is not None:
            text, sound = line
            try:
                pcm = await sound
            except Exception as exc:  # noqa: BLE001 — 这一句念不出来,接着下一句
                logger.warning("本机实时对话:有一句没念出来: %s", exc)
                pcm = b""
            while self._said and not self._spoken:  # 想好了他正说着:等他说完再出声
                await asyncio.sleep(_FRAME_S)
            # 前一句快放完了才交下一句:被打断时,没说出口的就真的没说,也不会记成说过
            await asyncio.sleep(max(0.0, self._sounds_until - time.monotonic() - _AHEAD_S))
            self._note_spoken(text)
            self._spoken.append(text)
            self._sounds_until = max(time.monotonic(), self._sounds_until) + len(pcm) / 2 / self.output_rate
            await self._out(DuplexEventType.ASSISTANT_TEXT_DELTA, text=text)
            if pcm:
                await self._out(DuplexEventType.ASSISTANT_AUDIO_DELTA, audio_b64=base64.b64encode(pcm).decode())
