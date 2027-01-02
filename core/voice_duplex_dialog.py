"""core.voice_duplex_dialog — 本机的一场实时对话(双工)。

``DuplexSession`` 只管一条连接上的帧;这里管**对话**:声音放出来、字跟着声音走、人插话时停对那一句、
说话时让它看见屏幕、连接断了接回来。``VoiceLoop`` 负责麦克风和「双工 / 回合制」二选一。

时序(这一层存在的理由)
------------------------
* 模型生成得比说得快:一段一分钟的回答几秒就全到了。所以「它生成完了」和「它说完了」是两件事 —— 字幕、
  记进对话的内容都按**喇叭放到哪儿**算,不按收到哪儿算。被打断时没说出口的那截,面板上没有、记忆里也没有。
* 人说的话的**文字**,比模型对它的回答到得还晚(转写另跑)。拿到文字再决定「要不要打断」时,正在生成的已经是
  新的回答 —— 所以打断只针对「人开口那一刻正在说的那一句」,新的回答不动。
* 光是出声不等于打断:先压低音量,看说的是「嗯」还是正经一句话(``classify_barge_in``)。说得够久就不等文字了。
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Deque, List, Optional, Tuple

from core.voice_duplex_session import DuplexEvent, DuplexEventType, PcmPlayer, ducking_enabled

logger = logging.getLogger("Galaxy.VoiceDuplex")

#: 说这么久(秒,含服务端判定说完的静音)就是正经一句话,不等文字出来再停。
_LONG_ENOUGH_S = 1.5
#: 一口气说了这么久(秒)还没停,也是正经一句话:不等他说完,现在就闭嘴。
_STILL_TALKING_S = 1.0
#: 回答的字幕最多等人那句话的文字这么久(秒):面板上要先有问、后有答。
_WAIT_FOR_WORDS_S = 2.0
#: 字幕对声音的刷新间隔(秒)。
_CAPTION_TICK_S = 0.05
#: 喇叭安静这么久(秒)才算说完:两块声音之间的网络小缝不算停顿。
_QUIET_S = 0.35
#: 连接断了,隔多久(秒)再接。都不成就退回回合制。
_RETRY_S = (0.3, 1.0, 2.0)
#: 一条连接活过这么久(秒)才算「接上了」,之前的失败次数清零;否则连上就断会没完没了地重来。
_STABLE_S = 20.0
#: 画面变了就给它看,离上次有人说话越久看得越慢:(多少秒以内, 隔几秒看一次)。再久就不发了 ——
#: 每张都算钱,还一直留在它的上下文里;那时候由 core.ambient_attention_loop 看着,有事要说才叫它开口。
_LOOK_PACE = ((15.0, 2.0), (120.0, 10.0))
#: 摄像头画面的最长边:人一直在动,张张都算「变了」,所以比屏幕小。
_CAMERA_EDGE = 768
#: 画面里变了的点少于这个比例就当没变:岛上的声波、时钟在走,不值得再发一张(每张都算钱,还一直留在上下文里)。
_SAME_PICTURE = 0.005


@dataclass
class _Turn:
    """人开口的那一刻:喇叭排到了哪儿、正在说的是第几段回答。"""

    mark: int
    answer: int
    over_speech: bool  # 开口时它正在说话(不是的话,「嗯」就是正经回答)
    at: float
    talking: bool = True
    held_since: float = 0.0
    settled: bool = False


#: 本机此刻正在进行的那场实时对话。
_live: Optional["DuplexDialog"] = None


def live_dialog() -> Optional["DuplexDialog"]:
    """本机正开着的实时对话;没有就是 None。它在,自己开口的话就由它说 —— 别另起一个声音。"""
    return _live


def _tiny(data: str) -> Any:
    """缩小的灰度图,只用来看变没变;读不出来就拿原文当。"""
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[-1])))
        return img.convert("L").resize((384, 216))
    except Exception:  # noqa: BLE001
        return data


def _same_picture(a: Any, b: Any) -> bool:
    if a is None or isinstance(a, str) or isinstance(b, str):
        return a == b
    from PIL import ImageChops

    return sum(ImageChops.difference(a, b).histogram()[24:]) < _SAME_PICTURE * 384 * 216


class DuplexDialog:
    """一场实时对话。``session`` 会在断线重连时换掉,其余(播放器、在场、智能体)一直是同一套。"""

    def __init__(
        self,
        session: Any,
        *,
        reopen: Callable[[Any], Awaitable[Any]],
        on_end: Callable[[bool], None],
        bridge: Any = None,
        agent: Any = None,
        player: Any = None,
    ) -> None:
        self.session = session
        self.bridge = bridge
        self.agent = agent
        self.player = player or PcmPlayer(sample_rate=session.output_rate)
        self._reopen = reopen
        self._on_end = on_end
        self._tasks: List[asyncio.Task] = []
        self._turns: Deque[_Turn] = deque()
        #: (喇叭放到哪儿时出、第几段回答、文字;None = 这一段说完了)
        self._captions: Deque[Tuple[int, int, Optional[str]]] = deque()
        self._has_captions = asyncio.Event()
        self._panel_open = False
        self._voice = asyncio.Event()  # 有声音排上队了
        self._watch: Optional[asyncio.Task] = None  # 人开了口:一直说下去就停
        self._look = asyncio.Event()
        self.words_heard = 0  # 听清过他几句
        self._talked_at = 0.0  # 上次有人(人或它)说话
        self._shown: dict = {}  # 画面来源 → 上次给它看的那一张(缩小的灰度图)

    # ── 生命周期 ──────────────────────────────────────────────────────────

    async def start(self) -> None:
        global _live
        await asyncio.to_thread(self.player.start)
        if self.bridge is not None:
            await self.bridge.open()
        loops = (self._run(), self._captions_loop(), self._mouth_loop(), self._look_loop())
        self._tasks = [asyncio.ensure_future(t) for t in loops]
        _live = self

    async def close(self) -> None:
        global _live
        if _live is self:
            _live = None
        tasks, self._tasks = self._tasks + ([self._watch] if self._watch else []), []
        for t in tasks:
            if t is not asyncio.current_task():
                t.cancel()
        await asyncio.to_thread(self.player.stop)
        if self.agent is not None:
            self.agent.on_call_closed()
        await self.session.close()
        self._close_panel()
        # 先断实时通路,再宣告主体回到静默;漏掉的话外壳会一直呼吸下去
        if self.bridge is not None:
            await self.bridge.close()

    async def send_audio(self, pcm16: bytes) -> bool:
        return await self.session.send_audio(pcm16)

    async def stop_speaking(self) -> None:
        """人按了「停」:正在说的这一句停下(服务端、喇叭、字幕都停),会话留着。"""
        try:
            await self.session.interrupt()
        except Exception as exc:  # noqa: BLE001 — 服务端没收到也要把本地停干净
            logger.debug("双工:停止时让服务端停下失败: %s", exc)
        self._captions.clear()
        self.player.flush()
        self.player.unduck()
        await self._said()

    # ── 它自己要开口 ──────────────────────────────────────────────────────

    def quiet_for(self) -> float:
        """多少秒没人说话了;正说着是 0。"""
        if self.player.speaking or any(t.talking for t in self._turns):
            return 0.0
        return time.monotonic() - self._talked_at

    def recent(self) -> List[dict]:
        """最近说过的几句(``role`` / ``content``)。"""
        return list(self.agent.transcript) if self.agent is not None else []

    async def speak_up(self, note: str) -> bool:
        """没人问,它有话要说:先看一眼现在的画面,再由这同一个声音说。人正说着就等他说完。"""
        if not self.session.connected:
            return False
        try:
            await self.look()
        except Exception as exc:  # noqa: BLE001 — 看不见也能说
            logger.debug("双工:开口前没看成: %s", exc)
        if self.agent is not None:
            return await self.agent.say(note)
        return await self.session.send_note(note)

    # ── 连接 ──────────────────────────────────────────────────────────────

    async def _run(self) -> None:
        tries = 0
        while True:
            since = time.monotonic()
            await self._listen(self.session)
            if time.monotonic() - since > _STABLE_S:
                tries = 0
            fresh = None
            while fresh is None and tries < len(_RETRY_S) and not self.session.closed_by_us:
                await asyncio.sleep(_RETRY_S[tries])
                tries += 1
                if not self.session.closed_by_us:
                    fresh = await self._reopen(self.session)
            if self.session.closed_by_us or fresh is None:
                if fresh is not None:
                    await fresh.close()
                break
            self._take(fresh)
            logger.info("双工:连接断开后已接回(第 %d 次)", tries)
        halted = self.session.closed_by_us
        if not halted:
            logger.warning("双工:接不回去(%s),改用回合制语音", self.session.last_error)
        self._on_end(halted)

    def _take(self, session: Any) -> None:
        self.session = session
        self._turns.clear()
        self._shown.clear()  # 新的会话什么都没看过
        self.player.unduck()
        for holder, name in ((self.bridge, "_session"), (self.agent, "session")):
            if holder is not None:
                setattr(holder, name, session)

    async def _listen(self, session: Any) -> None:
        async for ev in session.events():
            try:
                if self.agent is not None:
                    await self.agent.on_event(ev)
                await self.on_event(ev)
            except Exception as exc:  # noqa: BLE001 — 一条事件处理不了,不能让它从此不说话
                logger.warning("双工:处理 %s 出错(跳过): %s", ev.type.value, exc)
            if ev.type is DuplexEventType.SESSION_CLOSED:
                return

    # ── 事件 ──────────────────────────────────────────────────────────────

    async def on_event(self, ev: DuplexEvent) -> None:
        kind = ev.type
        if kind is DuplexEventType.ASSISTANT_AUDIO_DELTA and ev.audio_b64:
            self.player.play(base64.b64decode(ev.audio_b64))
            self._voice.set()
        elif kind is DuplexEventType.ASSISTANT_TEXT_DELTA and ev.text:
            self._caption(ev.answer, ev.text)
        elif kind is DuplexEventType.RESPONSE_DONE:
            self._caption(ev.answer, None)
            for turn in [t for t in self._turns if t.answer < ev.answer]:
                # 它都答完了,人那句的文字还没来:不等了
                await self._settle(turn, interrupt=True)
                self._turns.remove(turn)
        elif kind is DuplexEventType.USER_SPEECH_STARTED:
            await self._on_speech_started(ev)
        elif kind is DuplexEventType.USER_SPEECH_STOPPED:
            if self._turns:
                self._turns[-1].talking = False
            if self._turns and time.monotonic() - self._turns[-1].at >= _LONG_ENOUGH_S:
                await self._settle(self._turns[-1], interrupt=True)
        elif kind is DuplexEventType.FINAL_TRANSCRIPT:
            await self._on_words(ev)

    async def _on_speech_started(self, ev: DuplexEvent) -> None:
        now = time.monotonic()
        self._talk_goes_on()
        turn = _Turn(self.player.queued, ev.answer, self.player.speaking or bool(self._captions), now)
        if ev.interrupted:  # 对方已经判定是打断(Gemini),那一句不会再有了;人的话此前已经给出来
            await self._settle(turn, interrupt=True)
            return
        self._turns.append(turn)
        if ducking_enabled():
            if turn.over_speech:  # 它没在说话就没什么可压的,别把接下来的回答压低了
                self.player.duck()
                self._watch = asyncio.ensure_future(self._stop_if_still_talking(turn))
        else:
            await self._settle(turn, interrupt=True)

    async def _stop_if_still_talking(self, turn: _Turn) -> None:
        await asyncio.sleep(_STILL_TALKING_S)
        if turn.talking and turn in self._turns:
            await self._settle(turn, interrupt=True)

    async def _on_words(self, ev: DuplexEvent) -> None:
        from core.voice_dialog_policy import BARGE_IN_BACKCHANNEL, backchannel_tolerance_enabled, get_dialog_policy
        from core.voice_echo_guard import VERDICT_SELF_ECHO, classify_asr_text

        # 没有「开口」事件的(Gemini 只在打断时才说):它没在说话,就是正经一句
        turn = self._turns.popleft() if self._turns else _Turn(0, 0, False, time.monotonic())
        self._talk_goes_on()
        text = ev.text.strip()
        if not text or classify_asr_text(text)[0] == VERDICT_SELF_ECHO:  # 咳嗽、噪声,或自己的声音绕了回来
            await self._settle(turn, interrupt=False)
            return
        self.words_heard += 1
        nod = (
            turn.over_speech
            and backchannel_tolerance_enabled()
            and get_dialog_policy().classify_barge_in(text) == BARGE_IN_BACKCHANNEL
        )
        await self._settle(turn, interrupt=not nod)
        self._panel("user", text)
        if nod:
            logger.info("双工:应答(非打断),接着说: %s", text[:20])
        elif self.bridge is not None:  # 应答不进记忆,它不是内容
            await self.bridge.note_user_turn(text)

    async def _settle(self, turn: _Turn, *, interrupt: bool) -> None:
        """人那一声的结论:接着说,还是到此为止(只停他开口时正在说的那一句)。"""
        if turn.settled:
            return
        turn.settled = True
        if interrupt and turn.over_speech or interrupt and self.session.is_answering(turn.answer):
            await self.session.interrupt(turn.answer)
            self.player.drop_until(turn.mark)
            self._captions = deque(c for c in self._captions if c[1] > turn.answer)
            await self._said()
        self.player.unduck()

    # ── 字跟着声音走 ──────────────────────────────────────────────────────

    def _caption(self, answer: int, text: Optional[str]) -> None:
        self._captions.append((self.player.queued, answer, text))
        self._has_captions.set()

    async def _captions_loop(self) -> None:
        while True:
            await self._has_captions.wait()
            await self.show_captions()
            if not self._captions:
                self._has_captions.clear()
            else:
                await asyncio.sleep(_CAPTION_TICK_S)

    async def show_captions(self) -> None:
        """把喇叭已经放到的字发出去。没有喇叭时声音没排队,字就立刻出。"""
        due = ""
        while self._captions:
            at, answer, text = self._captions[0]
            if at > self.player.played or self._waits_for_words(answer):
                break
            self._captions.popleft()
            if text is not None:
                due += text
                continue
            self._speak_words(due)
            due = ""
            await self._said()
        self._speak_words(due)

    def _waits_for_words(self, answer: int) -> bool:
        """这是对人那句话的回答,而那句话的文字还没到:先等一等,面板上才是先问后答。"""
        turn = self._turns[0] if self._turns else None
        if turn is None or answer <= turn.answer:
            return False
        turn.held_since = turn.held_since or time.monotonic()
        return time.monotonic() - turn.held_since < _WAIT_FOR_WORDS_S

    def _speak_words(self, text: str) -> None:
        if not text:
            return
        self._talked_at = time.monotonic()
        if self.bridge is not None:
            self.bridge.note_assistant_delta(text)
        self._panel("ai", text, final=False)
        self._panel_open = True

    async def _said(self) -> None:
        """一段回答到此为止(说完了,或被打断):说出口的部分记进对话,面板上那一段合上。"""
        if self.bridge is not None:
            await self.bridge.note_assistant_done()
        self._close_panel()

    def _close_panel(self) -> None:
        if self._panel_open:
            self._panel_open = False
            self._panel("ai", "", final=True)

    @staticmethod
    def _panel(role: str, text: str, *, final: bool = True) -> None:
        try:
            from core.lumiv_websocket_bridge import emit_conversation

            emit_conversation(role, text, source="voice", final=final)
        except Exception as exc:  # noqa: BLE001
            logger.debug("emit_conversation 跳过(非致命): %s", exc)

    # ── 说话的样子跟着声音走 ──────────────────────────────────────────────

    async def _mouth_loop(self) -> None:
        """喇叭响着,桌面上的它就在说话(岛上的声波、桌宠、第三态);放完或被打断就停。

        跟回合制语音走同一个口(``set_ai_speaking``),按喇叭真的在不在响算,不按收没收到算。
        """
        while True:
            await self._voice.wait()
            self._voice.clear()
            if not self.player.speaking:
                continue
            self._show_speaking(True)
            try:
                quiet_since = time.monotonic()
                while time.monotonic() - quiet_since < _QUIET_S:
                    await asyncio.sleep(_CAPTION_TICK_S)
                    if self.player.speaking:
                        quiet_since = time.monotonic()
            finally:  # 通话挂断时也要停下来,否则它一直张着嘴
                self._show_speaking(False)

    @staticmethod
    def _show_speaking(on: bool) -> None:
        try:
            from core.lumiv_websocket_bridge import set_ai_speaking

            set_ai_speaking(on)
        except Exception as exc:  # noqa: BLE001
            logger.debug("set_ai_speaking 跳过(非致命): %s", exc)

    # ── 说着话就一直看得见 ────────────────────────────────────────────────

    def _talk_goes_on(self) -> None:
        self._talked_at = time.monotonic()
        self._look.set()

    async def _look_loop(self) -> None:
        """说着话,就一直把感知里的屏幕 / 摄像头画面(变了的)给它看;没人说话就越看越慢,再久就停。

        画面只取感知那边已经在采的:没开感知、按了隐私暂停,这里就什么都没有。
        """
        while True:
            quiet = time.monotonic() - self._talked_at
            every = next((gap for within, gap in _LOOK_PACE if quiet < within), 0.0)
            if not every or not self._talked_at:
                self._look.clear()
                await self._look.wait()
                every = _LOOK_PACE[0][1]
            self._look.clear()
            try:
                await self.look()
            except Exception as exc:  # noqa: BLE001 — 看不见不影响说话
                logger.debug("双工:画面没送出去: %s", exc)
            await asyncio.sleep(_LOOK_PACE[0][1])
            try:  # 看得慢的时候,一有人开口马上看一眼
                await asyncio.wait_for(self._look.wait(), timeout=every - _LOOK_PACE[0][1])
            except asyncio.TimeoutError:
                pass

    async def look(self) -> int:
        if not self.session.supports_video_uplink():
            return 0
        from core.agent.multimodal_messages import fit_for_model
        from core.perception.desktop_perception_store import get_desktop_perception_store

        media, sent = get_desktop_perception_store().snapshot_media(), 0
        for kind in ("screen", "camera"):
            data = media.get(f"{kind}_b64")
            if not data:
                continue
            tiny = await asyncio.to_thread(_tiny, data)
            if _same_picture(self._shown.get(kind), tiny):
                continue
            edge = self.session.adapter.image_edge
            if kind == "camera":
                edge = min(edge, _CAMERA_EDGE)
            small, mime = await asyncio.to_thread(fit_for_model, data, media[f"{kind}_mime"], edge)
            if await self.session.send_video_frame(base64.b64decode(small.split(",", 1)[-1]), mime):
                self._shown[kind] = tiny
                sent += 1
        return sent
