"""High-level audio capture service for the Galaxy multimodal pipeline.

Wraps :class:`AudioIngestPipeline` and :class:`MultimodalIngressBus` to
provide a single entry point for starting/stopping microphone capture with
observability, runtime event emission, and a callback interface suitable
for ASR or agent consumption.

Usage::

    service = AudioCaptureService()
    service.add_asr_callback(my_asr_handler)   # (AudioState, SignalQuality) -> None
    await service.start()
    # ... later ...
    await service.stop()

Graceful degradation
--------------------
If ``sounddevice`` is not installed, :meth:`start` returns immediately
without raising.  Downstream consumers receive ``DEVICE_UNAVAILABLE``
quality signals.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, List, Optional

import numpy as np

if TYPE_CHECKING:  # 仅类型检查:WhisperASR 实际用时在方法内懒导入(见 add_whisper_callback)
    from core.asr import WhisperASR

from .audio_features import AudioState
from .audio_ingest import (
    AudioIngestConfig,
    acquire_shared_audio_pipeline,
    release_shared_audio_pipeline,
    shared_audio_pipeline_refcount,
)
from .multimodal_events import (
    AudioQualityDegradedEvent,
    AudioStreamErrorEvent,
    AudioStreamStartedEvent,
    AudioStreamStoppedEvent,
    MultimodalEvent,
)
from .signal_quality import SignalQuality
from .utterance import UtteranceCutter

# RUF006: retain fire-and-forget create_task results so the event loop's weak
# reference can't let them be garbage-collected mid-execution.
_BACKGROUND_TASKS: set = set()

logger = logging.getLogger(__name__)

#: 人声的大致响度(浮点样本的均方根)。安静房间的底噪在 0.001–0.005,说话在 0.02 以上。
_VOICE_LEVEL_RMS = 0.02
#: 这么多块(约半秒)人声级别的响动都没被判成说话,才值得告诉人「说了没听见」。
_LOUD_CHUNKS_TO_WARN = 5


def _rms(samples) -> float:
    try:
        return float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
    except Exception:  # noqa: BLE001 — 诊断用,算不出来就当安静
        return 0.0


# Latency threshold above which a quality-degraded event is emitted (ms)
_LATENCY_WARNING_MS: float = 200.0


@dataclass
class AudioCaptureConfig:
    """Configuration for :class:`AudioCaptureService`.

    Attributes
    ----------
    sample_rate         Microphone sample rate in Hz.
    chunk_duration_ms   Target chunk duration in milliseconds.
    device              sounddevice device index (None = system default).
    latency_warning_ms  Threshold above which audio latency is flagged.
    trace_id            Optional trace correlation ID passed to events.
    runtime_session_id  Optional runtime session ID passed to events.
    """

    sample_rate: int = 16000
    chunk_duration_ms: int = 100
    device: Optional[int] = None
    latency_warning_ms: float = _LATENCY_WARNING_MS
    trace_id: Optional[str] = None
    runtime_session_id: Optional[str] = None


_PEEK_EVERY_S = 2.0


def _it_is_speaking() -> bool:
    from core.speech_output import is_speaking

    return is_speaking()


class AudioCaptureService:
    """High-level microphone capture service with runtime event emission.

    The service shares the process-wide :class:`AudioIngestPipeline` and acts as a
    consumer.  It forwards audio frames to registered ASR/agent callbacks and
    emits structured :class:`MultimodalEvent` objects for observability.

    Thread safety
    -------------
    :meth:`start` and :meth:`stop` must be called from within an asyncio
    event loop.  :meth:`add_asr_callback` and :meth:`add_event_listener` are
    safe to call before :meth:`start`.
    """

    def __init__(self, config: Optional[AudioCaptureConfig] = None) -> None:
        self.config = config or AudioCaptureConfig()
        # 取【进程级共享】采集管线而不是自己再开一路 —— 麦克风只有一个，
        # 常驻感知 bus 与本服务此前各建一个实例、各开一路 sd.InputStream。
        # 共享后采集只发生一次，双方都往同一条流上挂回调（add_callback 本就扇出）。
        self._attached = False
        self._attach()
        self._asr_callbacks: List[Callable[[AudioState, SignalQuality], None]] = []
        self._event_listeners: List[Callable[[MultimodalEvent], None]] = []
        self._task: Optional[asyncio.Task] = None

        # Metrics
        self._chunks_processed: int = 0
        self._start_ts: Optional[float] = None
        # 语音输入链路诊断计数(供可见的一次性诊断看门狗判断"死在哪一步"):
        #   收到音频块 / 其中被 VAD 判为"说话"的块 / 成功转写出文字的次数。
        self._chunks_seen: int = 0
        self._has_asr = False  # 在这台机器上转写;实时语音不转写,直接把声音送出去
        self._speech_chunks: int = 0
        self._transcripts: int = 0
        #: 有人声那么响、VAD 却没判成「说话」的块 —— 区分「这 20 秒没人说话」和「说了没听见」。
        self._loud_unspoken: int = 0
        self._diag_task: Optional[asyncio.Task] = None

        # Voice input callback — invoked when ASR produces text
        self.on_voice_input: Optional[Callable[[str], None]] = None
        # 它正在念、人又一直在说:不等这句说完,每两秒先听一下说的什么,交给这里决定停不停。
        # 返回 True = 那是它自己的声音,这段不要了。
        self.on_talking_over: Optional[Callable[[str], bool]] = None

        # 主事件循环引用——ASR 转写现在跑在线程池 worker 线程里(见
        # add_whisper_callback),worker 线程没有"当前运行的事件循环"，
        # asyncio.create_task() 在那里会直接 RuntimeError。start() 里捕获，
        # _emit_voice_input 据此用 run_coroutine_threadsafe 跨线程安全调度。
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _attach(self) -> None:
        if self._attached:
            return
        self._attached = True
        self._pipeline = acquire_shared_audio_pipeline(
            AudioIngestConfig(
                sample_rate=self.config.sample_rate,
                chunk_duration_ms=self.config.chunk_duration_ms,
                device=self.config.device,
            )
        )
        self._pipeline.add_callback(self._on_audio_chunk)

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    @property
    def is_available(self) -> bool:
        """True if sounddevice is importable on this host."""
        return self._pipeline.is_available

    def add_asr_callback(self, cb: Callable[[AudioState, SignalQuality], None]) -> None:
        """Register a callback invoked with each new :class:`AudioState`.

        Suitable for wiring directly into an ASR or agent pipeline.
        """
        self._asr_callbacks.append(cb)

    def add_event_listener(self, listener: Callable[[MultimodalEvent], None]) -> None:
        """Register a listener for :class:`MultimodalEvent` objects."""
        self._event_listeners.append(listener)

    def get_latest(self) -> tuple:
        """Return ``(AudioState | None, SignalQuality)`` for the last chunk."""
        return self._pipeline.get_latest()

    # ------------------------------------------------------------------
    # Whisper ASR integration
    # ------------------------------------------------------------------

    def add_whisper_callback(
        self,
        whisper_asr: "WhisperASR",  # type: ignore[name-defined]
        language: str = "zh",
    ) -> None:
        """Register Whisper ASR callback: one transcription per finished sentence
        (see :mod:`core.multimodal.utterance`).

        Args:
            whisper_asr: WhisperASR instance for transcription.
            language: Language code for ASR (default "zh" for Chinese).

        Example::

            from core.asr import WhisperASR
            asr = WhisperASR(model_size="small")
            service.add_whisper_callback(asr, language="zh")
        """
        self._has_asr = True
        cutter = UtteranceCutter()
        peeked = 0

        def _hear(audio_np: np.ndarray, sample_rate: int) -> str:
            # 全模态服务在线就先让它听,拿不到再用传进来的 Whisper
            from core.modality_bridge import transcribe_pcm

            try:
                return (
                    transcribe_pcm(
                        audio_np,
                        sample_rate=sample_rate,
                        language=language,
                        fallback=lambda pcm, sr, lang: whisper_asr.transcribe(pcm, sample_rate=sr, language=lang),
                    )
                    or ""
                )
            except Exception as exc:
                logger.warning("Whisper ASR error: %s", exc)
                return ""

        def _finished(audio_np: np.ndarray, sample_rate: int) -> None:
            text = _hear(audio_np, sample_rate)
            if text:
                self._transcripts += 1  # 诊断:成功转写出文字
                logger.info("ASR result: %s", text)
                self._emit_voice_input(text)

        def _peek(audio_np: np.ndarray, sample_rate: int, nth: int) -> None:
            text = _hear(audio_np, sample_rate)
            if self._loop is not None and text:
                self._loop.call_soon_threadsafe(lambda: self.on_talking_over(text) and cutter.forget(nth))

        def _off_the_loop(job: Callable[[], None]) -> None:
            # 转写要几百毫秒到几秒,本回调跑在事件循环上:放到线程里,不冻住别的
            try:
                asyncio.get_running_loop().run_in_executor(None, job)
            except RuntimeError:
                job()

        def _asr_callback(state: AudioState, quality: SignalQuality) -> None:
            nonlocal peeked
            # Skip if audio quality is not usable or no samples
            if not quality.is_usable or len(state.samples) == 0:
                return

            if not state.is_speaking and _rms(state.samples) >= _VOICE_LEVEL_RMS:
                self._loud_unspoken += 1  # 诊断:有人声那么响,VAD 却没判成说话

            if state.is_speaking:
                self._speech_chunks += 1  # 诊断:VAD 判定为"说话"

            audio_np = cutter.feed(state.samples.copy(), state.sample_rate, state.is_speaking)
            if audio_np is not None:
                peeked = 0
                _off_the_loop(lambda: _finished(audio_np, state.sample_rate))
            elif self.on_talking_over is not None:
                said_s = cutter.samples_so_far / state.sample_rate
                if said_s < _PEEK_EVERY_S:
                    peeked = 0
                elif said_s >= (peeked + 1) * _PEEK_EVERY_S and _it_is_speaking():
                    peeked = int(said_s / _PEEK_EVERY_S)
                    so_far, nth = cutter.so_far(), cutter.nth
                    _off_the_loop(lambda: _peek(so_far, state.sample_rate, nth))

        self.add_asr_callback(_asr_callback)
        logger.info(
            "Whisper ASR callback registered (lang=%s)",
            language,
        )

    def _emit_voice_input(self, text: str) -> None:
        """Emit a voice input event to the registered callback.

        可能从主事件循环线程调用，也可能从 ASR 线程池 worker 线程调用(见
        add_whisper_callback 的转写现在跑在 run_in_executor 里)——两种情况
        都要能正确调度 async 回调，不能假设"当前线程就是事件循环线程"。
        """
        if self.on_voice_input is None:
            return
        try:
            if asyncio.iscoroutinefunction(self.on_voice_input):
                try:
                    # 在事件循环线程里调用:直接 create_task。
                    _bt = asyncio.get_running_loop().create_task(self.on_voice_input(text))  # noqa: RUF006
                    _BACKGROUND_TASKS.add(_bt)
                    _bt.add_done_callback(_BACKGROUND_TASKS.discard)
                except RuntimeError:
                    # 在 worker 线程里调用(无运行中的事件循环):跨线程安全调度
                    # 到 start() 时捕获的主循环。
                    if self._loop is not None and not self._loop.is_closed():
                        asyncio.run_coroutine_threadsafe(self.on_voice_input(text), self._loop)
                    else:
                        logger.debug("Voice input callback dropped: no usable event loop")
            else:
                self.on_voice_input(text)
        except Exception as exc:
            logger.debug("Voice input callback error: %s", exc)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start microphone capture in a background task.

        Returns immediately.  If already running, this is a no-op.
        """
        if self._task is not None and not self._task.done():
            logger.debug("AudioCaptureService already running")
            return

        self._attach()  # 停过又开的,重新挂上
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

        self._start_ts = time.monotonic()
        self._chunks_processed = 0
        self._chunks_seen = 0
        self._speech_chunks = 0
        self._transcripts = 0
        self._loud_unspoken = 0

        if not self.is_available:
            logger.warning("AudioCaptureService: sounddevice unavailable; skipping start")
            return

        self._emit_event(
            AudioStreamStartedEvent(
                trace_id=self.config.trace_id,
                runtime_session_id=self.config.runtime_session_id,
                sample_rate=self.config.sample_rate,
                chunk_duration_ms=self.config.chunk_duration_ms,
                device=self.config.device,
            )
        )
        self._task = asyncio.create_task(self._run(), name="audio_capture_service")
        self._diag_task = asyncio.create_task(self._voice_input_watchdog(), name="voice_input_watchdog")
        logger.info(
            "AudioCaptureService started (sr=%d, chunk_ms=%d)",
            self.config.sample_rate,
            self.config.chunk_duration_ms,
        )

    async def _voice_input_watchdog(self) -> None:
        """一次性【可见】诊断:启动 N 秒后按计数如实说清语音输入链路死在哪一步。

        真机排查痛点:整条链路只在 INFO/DEBUG 打日志,而用户控制台是 WARNING 级 →
        麦克风就算在工作也【看不到】,坏了更是"死得不明不白"。这里用 WARNING 级打一条
        (用户一定看得见),把黑盒变白盒:
          - 一个音频块都没收到 → 采集没打开(默认录音设备/权限/独占)。
          - 收到音频但 VAD 从未判"说话" → 麦克风增益太低/选错设备/环境太静。
          - 判过"说话"但没转写出文字 → Whisper 模型/语言问题。
          - 有转写 → 语音输入正常(如实报一次,消除"到底通没通"的疑虑)。
        GALAXY_VOICE_DIAG_S=0 可关;默认 20 秒。
        """
        try:
            delay = float(os.environ.get("GALAXY_VOICE_DIAG_S", "20") or "20")
        except (TypeError, ValueError):
            delay = 20.0
        if delay <= 0:
            return
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._transcripts > 0:
            logger.warning(
                "🎙️ 语音输入正常:%.0fs 内已转写 %d 段(收到音频块 %d、其中说话 %d)。",
                delay,
                self._transcripts,
                self._chunks_seen,
                self._speech_chunks,
            )
        elif self._chunks_seen == 0:
            logger.warning(
                "🎙️ 语音输入无效:%.0fs 内【麦克风一个音频块都没收到】——采集未打开。"
                "检查 Windows 声音设置→录制→默认麦克风(是否被禁用/拔出/被其它程序独占),"
                "或授予麦克风权限后重启。",
                delay,
            )
        elif not self._has_asr:
            logger.info("🎙️ 麦克风在收音(%.0fs 内 %d 块),直接送给实时语音。", delay, self._chunks_seen)
        elif self._speech_chunks == 0 and self._loud_unspoken < _LOUD_CHUNKS_TO_WARN:
            # 一直很安静 —— 这 20 秒没人说话,是正常的,不在控制台上念一遍(所有者真机日志里每次开机一条 WARNING)。
            logger.info("🎙️ 麦克风在收音,%.0fs 内(%d 块)都很安静,没人说话。", delay, self._chunks_seen)
        elif self._speech_chunks == 0:
            logger.warning(
                "🎙️ 麦克风收到了人声那么响的声音(%d 块),但 %.0fs 内【VAD 从未判定为说话】——"
                "多半是选错了输入设备或增益太低。VAD 已自适应噪声底,若仍不触发,"
                "请在系统里调高该麦克风输入音量,或设 GALAXY_VAD_MIN_FLOOR=0.001(更灵敏)后重跑。",
                self._loud_unspoken,
                delay,
            )
        else:
            logger.warning(
                "🎙️ 语音输入卡在转写:%.0fs 内检测到说话(%d 块)但【没转写出文字】——"
                "Whisper 模型/语言问题。可试 GALAXY_WHISPER_MODEL=small 提升准确度。",
                delay,
                self._speech_chunks,
            )

    async def stop(self) -> None:
        """Stop microphone capture and await the background task.

        走**引用计数**释放而不是直接 stop 管线：麦克风采集是进程级共享的，
        直接停会把另一个订阅方（常驻感知 bus）的耳朵一起关掉 —— 表现为
        "关掉语音循环之后，常驻感知就再也听不到声音了"。降到 0 才真正停流。
        """
        if self._attached:
            self._attached = False
            # 摘下来才算停:流可能还开着(常驻感知在听),不摘就会接着听写、接着回答
            self._pipeline.remove_callback(self._on_audio_chunk)
            release_shared_audio_pipeline()
        if self._diag_task is not None:
            self._diag_task.cancel()
            self._diag_task = None
        if self._task is not None:
            if shared_audio_pipeline_refcount():
                self._task.cancel()  # 别人还在听,流不会停,不用等
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None

        duration_s = time.monotonic() - self._start_ts if self._start_ts is not None else 0.0
        self._emit_event(
            AudioStreamStoppedEvent(
                trace_id=self.config.trace_id,
                runtime_session_id=self.config.runtime_session_id,
                reason="stopped",
                total_chunks_processed=self._chunks_processed,
                total_duration_s=duration_s,
            )
        )
        logger.info(
            "AudioCaptureService stopped (chunks=%d, duration=%.1fs)",
            self._chunks_processed,
            duration_s,
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _run(self) -> None:
        """Wrap pipeline.run() and emit error events on failure."""
        try:
            await self._pipeline.run()
        except Exception as exc:
            logger.warning("AudioCaptureService pipeline error: %s", exc)
            self._emit_event(
                AudioStreamErrorEvent(
                    trace_id=self.config.trace_id,
                    runtime_session_id=self.config.runtime_session_id,
                    error=str(exc),
                    recoverable=False,
                )
            )

    def _on_audio_chunk(self, state: AudioState, quality: SignalQuality) -> None:
        """Internal callback: update metrics, check latency, forward to ASR."""
        self._chunks_processed += 1

        # Latency / quality check
        latency_ms = quality.freshness_ms or 0.0
        if latency_ms > self.config.latency_warning_ms:
            self._emit_event(
                AudioQualityDegradedEvent(
                    trace_id=self.config.trace_id,
                    runtime_session_id=self.config.runtime_session_id,
                    latency_ms=latency_ms,
                    quality_flag=quality.flag.value,
                )
            )

        # Forward to registered ASR / agent consumers
        if len(state.samples):
            self._chunks_seen += 1  # 诊断:确有音频块流进来(麦克风采集在工作)
        for cb in list(self._asr_callbacks):
            try:
                cb(state, quality)
            except Exception as exc:
                logger.debug("ASR callback error: %s", exc)

    def _emit_event(self, event: MultimodalEvent) -> None:
        """Dispatch a :class:`MultimodalEvent` to all registered listeners."""
        for listener in list(self._event_listeners):
            try:
                listener(event)
            except Exception as exc:
                logger.debug("Event listener error: %s", exc)
