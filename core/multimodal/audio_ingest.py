"""Microphone capture pipeline with VAD and lightweight audio state features.

Runs in local/server contexts where *sounddevice* is available.
Degrades gracefully when the device is missing or permission is denied —
the pipeline returns immediately without raising, leaving the rest of the
system unaffected.
"""

from __future__ import annotations

import asyncio
import concurrent.futures as _futures
import logging
import threading as _threading
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, List, Optional

import numpy as np

from .audio_features import AudioState, extract_audio_features
from .portaudio import alone, look_again, opened
from .signal_quality import SignalQuality
from .vad import VADConfig, VoiceActivityDetector

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Optional sounddevice import
# ---------------------------------------------------------------------------
_SOUNDDEVICE_AVAILABLE = False
try:
    import sounddevice as _sd  # noqa: F401

    _SOUNDDEVICE_AVAILABLE = True
except Exception as exc:
    logger.debug("Suppressed: %s", exc)


@alone
def _resolve_input_device(sd, configured, sample_rate: int, channels: int):
    """选一个【真的能以目标参数打开】的输入设备,专治"默认录音设备被改/被拔/被独占
    → 之前能录、现在 device=None 直接打不开"这一最常见的麦克风失灵根因。

    顺序:显式 configured → 系统默认(None)→ 枚举里所有有输入通道的设备;每个候选
    用 sd.check_input_settings 实测能否以目标 sr/通道打开,第一个通过的即采用。全都
    不通过 → 返回 configured(维持原行为,让下面的 InputStream 抛错并打完整诊断)。
    仅在默认设备确实打不开时才改选别的,不打扰正常情形。
    """

    def _ok(dev) -> bool:
        try:
            sd.check_input_settings(device=dev, samplerate=sample_rate, channels=channels, dtype="float32")
            return True
        except Exception:
            return False

    candidates: List = [configured] if configured is not None else [None]  # 先试显式/系统默认
    try:
        for idx, dev in enumerate(sd.query_devices()):
            if dev.get("max_input_channels", 0) > 0 and idx not in candidates:
                candidates.append(idx)
    except Exception:
        pass
    for dev in candidates:
        if _ok(dev):
            return dev
    return configured


#: 开着的麦克风每 0.1 秒来一块;这么久一块都没有,就是断了(拔掉了,或被别的程序占走),不是安静
LOST_AFTER_S = 3.0
#: 断了以后隔多久再试一次:每次加倍,最多隔这么久
RETRY_AT_MOST_S = 30.0


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class AudioIngestConfig:
    """Configuration for the microphone ingest pipeline."""

    sample_rate: int = 16000  # Hz
    channels: int = 1
    chunk_duration_ms: int = 100  # Target chunk size (~10 Hz update rate)
    device: Optional[int] = None  # None → use system default microphone
    vad_config: Optional[VADConfig] = None


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


class AudioIngestPipeline:
    """Microphone capture pipeline with VAD and lightweight audio state.

    Usage::

        pipeline = AudioIngestPipeline()
        pipeline.add_callback(my_handler)
        await pipeline.run()          # blocks until stop() is called

    Or as an async generator::

        async for state, quality in pipeline.stream():
            ...
    """

    def __init__(self, config: Optional[AudioIngestConfig] = None) -> None:
        self.config = config or AudioIngestConfig()
        self._vad = VoiceActivityDetector(
            config=self.config.vad_config,
            sample_rate=self.config.sample_rate,
        )
        self._running = False
        self._quality: SignalQuality = SignalQuality.missing("Not started")
        self._latest_state: Optional[AudioState] = None
        self.device_name = ""  # 正在听的是哪个麦克风,给人看的
        self._callbacks: List[Callable[[AudioState, SignalQuality], None]] = []
        self._last_update_ts: Optional[float] = None
        #: 本来在收音、后来断了,正在想办法接回来
        self.lost = False
        self._aec_cancelled = False  # 上一块是否真的过了回声消除(而非旁通)
        self._aec_db = 0.0  # 上一块的总回声抑制量(dB)
        # 这条管线是不是已经有人在驱动了。共享实例化之后，两个订阅方（常驻感知 bus 与
        # 语音循环的采集服务）拿到的是**同一个对象**，各自都会 await run() —— 没有这道
        # 闸就是在同一个麦克风上又开了两路 sd.InputStream，正是共享实例要消除的那件事。
        # 用 threading 锁而不是 asyncio 锁：两个订阅方可能跑在不同事件循环里。
        self._run_claimed = False
        self._run_claim_lock = _threading.Lock()
        # 驱动**代次**。只有布尔标记不够：stop() 只清 _running，_run_claimed 要等上一轮
        # run() 的 finally 才清。若在这个窗口里重启（用户关掉语音再打开、换档重启语音
        # 循环），新的 run() 会看到"已被认领"而去等待，随后旧的 finally 清掉标记、
        # 新的等待结束就返回了 —— **流从此再也没开，日志里一个字都没有**。
        # 代次让每一轮驱动只清自己那一代的认领，与 core/native_modal.py 的 _gen 同款。
        self._run_session = 0
        self._driver: Optional[asyncio.Task] = None
        self._dsp_executor: Optional[_futures.ThreadPoolExecutor] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def is_available(self) -> bool:
        """True if sounddevice is importable on this host."""
        return _SOUNDDEVICE_AVAILABLE

    @property
    def delivering(self) -> bool:
        """此刻真有声音进来(不只是开着)。"""
        return self._running and not self.lost and self._latest_state is not None

    def add_callback(self, cb: Callable[[AudioState, SignalQuality], None]) -> None:
        """Register a callback invoked with each new AudioState."""
        self._callbacks.append(cb)

    def remove_callback(self, cb: Callable[[AudioState, SignalQuality], None]) -> None:
        if cb in self._callbacks:
            self._callbacks.remove(cb)

    def get_latest(self) -> tuple:
        """Return (AudioState | None, SignalQuality) for the most recent frame."""
        return self._latest_state, self._quality

    def stop(self) -> None:
        """Signal the run loop to stop."""
        self._running = False

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Start the microphone ingest loop.

        Returns immediately (without raising) when:
        - sounddevice is not installed
        - microphone permission is denied
        - the device is not found

        **可重入安全**：这条管线是进程级共享的，两个订阅方拿到的是同一个对象、各自都会
        ``await run()``。只有第一个调用方真正开流；后来者不再开第二路 ``sd.InputStream``
        （同一麦克风两个流正是共享实例要消除的那件事），而是等到流真正停下再返回 ——
        让 ``run()`` 的语义对每个调用方都一致：**返回 = 采集已结束**。
        """
        with self._run_claim_lock:
            # 已被认领**且流还活着** → 有人在正常驱动，搭车即可。
            # 已被认领但流已经停了 → 上一轮正在收尾，这次是"停了又起"，必须由我接手开流。
            riding = self._run_claimed and self._running
            if riding:
                watched_session = self._run_session
            else:
                self._run_session += 1
                my_session = self._run_session
                # 认领和「在跑」同一刻生效:采集任务要到下一拍才真的动,中间来的第二个订阅方得看得见
                self._run_claimed = self._running = True
        if riding:
            logger.debug("共享麦克风采集已有驱动方，本次 run() 不再开流，改为等待其结束")
            while True:
                with self._run_claim_lock:
                    if not self._run_claimed or self._run_session != watched_session:
                        return
                await asyncio.sleep(0.2)
        # 采集自己是一个任务,不挂在头一个来的订阅方身上:那一方走了(任务被取消),别人还在听,流不能跟着关。
        # 真正停下只有一条路:没人听了 → stop()。
        self._driver = asyncio.ensure_future(self._drive(my_session))
        await asyncio.shield(self._driver)

    async def _drive(self, my_session: int) -> None:
        try:
            await self._run_capture()
        finally:
            with self._run_claim_lock:
                # 只清自己那一代：若期间已被新一轮驱动接手，清掉就等于把活着的那轮
                # 标记成"没人驱动"，下一个 run() 会再开一路流。
                if self._run_session == my_session:
                    self._run_claimed = self._running = False

    async def _run_capture(self) -> None:
        """真正开流并跑采集循环。只由 :meth:`run` 的第一个调用方进入。"""
        if not _SOUNDDEVICE_AVAILABLE:
            self._quality = SignalQuality.device_unavailable()
            logger.warning("sounddevice is not available; audio ingest disabled")
            return

        import sounddevice as sd  # deferred to avoid import-time failure

        # 默认录音设备可能被改/被拔/被独占 → device=None 直接打不开(经典"之前能录现在
        # 不行")。这里先挑一个实测能打开的输入设备,默认可用就原样用,不可用才回退。
        # 枚举并实测输入设备、打开 PortAudio 流都是会阻塞的系统调用(Windows 上每个候选可能上百毫秒、
        # 开流可能数秒)—— 放在事件循环线程上，面板 / 对话 / 感知上传会一起停住。全部丢到工作线程。
        # 「在跑」从这里就算：线程里的等待会让出循环，第二个 run() 此时进来若看到 _running 还是 False，
        # 会以为没人驱动、再开一路流（共享管线的可重入闸就是靠它判断）。
        self._running = True
        self.lost, self._latest_state = False, None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # capture() must be called from within a running asyncio event loop.
            # Without one, the sounddevice callback cannot enqueue audio chunks
            # safely, so we exit early rather than silently misbehaving.
            logger.warning(
                "AudioIngestPipeline.capture() called with no running event loop — "
                "audio capture cannot start.  Call capture() from an async context."
            )
            self._quality = SignalQuality.device_unavailable()
            self._running = False  # 上面为了让出循环提前置了「在跑」
            return
        queue: asyncio.Queue = asyncio.Queue(maxsize=30)

        def _safe_put(chunk_: np.ndarray) -> None:
            # 在事件循环内执行:满了就丢帧。之前直接调度 queue.put_nowait,
            # QueueFull 在回调执行时抛进事件循环,每帧刷一条
            # "Exception in callback Queue.put_nowait" 错误日志。
            try:
                queue.put_nowait(chunk_)
            except asyncio.QueueFull:
                pass  # drop frame rather than block

        def _sd_callback(indata: np.ndarray, frames: int, time_info, status) -> None:
            if status:
                logger.debug("sounddevice status: %s", status)
            chunk = indata[:, 0].copy() if indata.ndim > 1 else indata.flatten().copy()
            try:
                loop.call_soon_threadsafe(_safe_put, chunk)
            except RuntimeError:
                pass  # loop closed during shutdown — drop

        self._quality = SignalQuality.ok()

        # AEC 要有参考信号才有意义,而参考信号来自系统播放声回环采集。在这里顺手确保
        # 它起来,避免出现"AEC 装上了但没人喂参考"这种写了没接的状态 —— 那种状态下
        # AEC 会永远走 reference_silent 旁通,且毫无声响。不可用时它自己会记 WARNING。
        try:
            from core.multimodal.system_audio_capture_service import ensure_started

            ensure_started(self.config.sample_rate)
        except Exception as exc:  # noqa: BLE001
            logger.debug("回环采集自启跳过(麦克风链路不受影响): %s", exc)

        try:
            stream = await self._open_stream(sd, _sd_callback)
            logger.info(
                "Audio ingest started (sr=%d, chunk_ms=%d)",
                self.config.sample_rate,
                self.config.chunk_duration_ms,
            )
            wait = 1.0
            while stream is not None:
                try:
                    heard = await self._listen(queue)
                finally:
                    await self._close_stream(stream)
                if not self._running:
                    break
                wait = 1.0 if heard else min(wait * 2, RETRY_AT_MOST_S)
                stream = await self._reopen(sd, _sd_callback, wait)

        except PermissionError:
            self._quality = SignalQuality.permission_denied()
            logger.warning("Microphone permission denied")
        except Exception as exc:
            logger.debug("Fallback triggered: %s", exc)
            self._quality = SignalQuality.degraded(str(exc))
            # 真机常见:PortAudio "Unanticipated host error [PaErrorCode -9999]" +
            # "MME error 1" —— Windows MME 后端打不开默认录音设备的经典组合，
            # 通常是驱动/独占模式占用问题，与本仓库代码无关，此环境也无法复现。
            # 之前只打一行原始异常文本，排查时两眼一抹黑。这里在同一次失败里
            # 顺手枚举一次可用设备/host API，把诊断信息打进同一条日志——下次
            # 真机复现时，日志本身就能看出"到底有没有可用设备、默认设备是谁"，
            # 而不必再靠猜。绝不影响主流程(仅诊断，任何异常都吞掉)。
            _diag = ""
            try:
                devices = await asyncio.to_thread(alone(sd.query_devices))
                hostapis = await asyncio.to_thread(alone(sd.query_hostapis))
                default_in = sd.default.device[0] if hasattr(sd.default, "device") else None
                _diag = (
                    f" | 诊断:默认输入设备索引={default_in}，"
                    f"可用设备数={len(devices)}，"
                    f"host API={[h.get('name') for h in hostapis]}"
                )
            except Exception:
                _diag = " | 诊断:枚举设备本身也失败(可能压根没有录音设备)"
            logger.warning(
                "Audio ingest error: %s%s —— 常见于 Windows MME 后端打不开默认"
                "录音设备(驱动/独占模式占用);不影响其它功能，语音走独立的 "
                "Whisper 采集路径。可尝试:Windows 声音设置 → 录制 → 默认设备 "
                '→ 属性 → 高级 → 取消勾选"允许应用程序独占控制"。',
                exc,
                _diag,
            )
        finally:
            self._running = self.lost = False
            logger.info("Audio ingest stopped")

    async def _open_stream(self, sd: Any, callback: Callable[..., None]) -> Any:
        """挑一个打得开的输入设备,开流。打不开就抛。全在工作线程里,不占事件循环。"""
        cfg = self.config
        device = await asyncio.to_thread(_resolve_input_device, sd, cfg.device, cfg.sample_rate, cfg.channels)
        if device != cfg.device:
            logger.warning(
                "默认录音设备不可用,已回退到输入设备 index=%s(原 device=%s)。"
                "如非预期,Windows 声音设置→录制里确认默认麦克风。",
                device,
                cfg.device,
            )

        @alone
        def _open() -> Any:
            return opened(
                sd.InputStream(
                    samplerate=cfg.sample_rate,
                    channels=cfg.channels,
                    dtype="float32",
                    blocksize=max(1, int(cfg.sample_rate * cfg.chunk_duration_ms / 1000)),
                    device=device,
                    callback=callback,
                )
            )

        stream = await asyncio.to_thread(_open)
        await asyncio.to_thread(alone(stream.__enter__))  # 与 `with` 同一件事(启动流)，只是不在循环线程上做
        try:
            self.device_name = str((await asyncio.to_thread(alone(sd.query_devices), stream.device))["name"])
        except Exception as exc:  # noqa: BLE001 — 只是给人看的名字
            logger.debug("问不出麦克风的名字: %s", exc)
        return stream

    async def _close_stream(self, stream: Any) -> None:
        try:
            await asyncio.to_thread(alone(stream.__exit__), None, None, None)
        except Exception as exc:  # noqa: BLE001 — 设备已经没了,关不掉是常事
            logger.debug("关麦克风的流失败: %s", exc)

    async def _listen(self, queue: asyncio.Queue) -> bool:
        """收音,直到叫停或断了才返回。返回这一次有没有收到过声音。"""
        heard, last = False, time.monotonic()
        while self._running:
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if time.monotonic() - last < LOST_AFTER_S:
                    continue
                if not self.lost:
                    logger.warning("麦克风没有声音进来了(拔掉了,或被别的程序占走),接回来之前会一直试")
                self.lost = True
                self._quality = SignalQuality.degraded("microphone stopped delivering")
                break
            if self.lost:
                logger.warning("麦克风接回来了")
                self.lost = False
            heard, last = True, time.monotonic()
            await self._process_chunk(chunk)
        return heard

    async def _reopen(self, sd: Any, callback: Callable[..., None], wait: float) -> Any:
        """一直试到重新开出一条流;中途叫停返回 ``None``。"""
        while True:
            until = time.monotonic() + wait
            while self._running and time.monotonic() < until:
                await asyncio.sleep(0.2)
            if not self._running:
                return None
            try:
                await asyncio.to_thread(look_again, sd)
                return await self._open_stream(sd, callback)
            except Exception as exc:  # noqa: BLE001
                logger.debug("麦克风还接不回来: %s", exc)
                wait = min(wait * 2, RETRY_AT_MOST_S)

    def _cancel_echo(self, chunk: np.ndarray) -> np.ndarray:
        """把扬声器正在放的内容从麦克风信号里减掉(AEC)。降级安全,永不抛出。

        必须发生在 **VAD 之前**:AI 朗读期间麦克风采到的回声会让 VAD 一直判"有人在
        说话",整段音频被攒起来送去转写,ASR 拿到的是"用户语音 + AI 语音"的混合波形。
        在这里减掉,下游 VAD / 特征提取 / ASR 全部受益,不必各自处理。

        参考信号由 ``system_audio_capture_service`` 的回环采集提供;没有参考信号时
        AEC 自己会走 ``reference_silent`` 旁通、原样返回,所以这条路径在没有回环设备的
        机器上完全无害。
        """
        try:
            from core.multimodal.acoustic_echo_canceller import get_echo_canceller

            aec = get_echo_canceller(self.config.sample_rate)
            out = aec.process(chunk)
            # 记下这一块的实况:是真消了还是旁通了、消掉多少。写进 AudioState 之后
            # 常驻感知的"世界"里就能分清「听到的是干净的」还是「没消过」——
            # 而不是只有一个调试路由看得见。
            snap = aec.snapshot()
            self._aec_cancelled = bool(out is not chunk)
            self._aec_db = float(snap.get("total_erle_db") or snap.get("erle_db") or 0.0)
            return out
        except Exception as exc:  # noqa: BLE001 — 上行通路绝不能因 AEC 断掉
            logger.debug("AEC 跳过(本块原样通过): %s", exc)
            self._aec_cancelled = False
            self._aec_db = 0.0
            return chunk

    def _dsp_pool(self) -> _futures.ThreadPoolExecutor:
        """这条管线专用的单线程池。**单线程**是有意的：AEC / VAD 都是带状态的，块序不能乱。"""
        pool = getattr(self, "_dsp_executor", None)
        if pool is None:
            with self._run_claim_lock:
                pool = getattr(self, "_dsp_executor", None)
                if pool is None:
                    pool = self._dsp_executor = _futures.ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="audio-dsp"
                    )
        return pool

    def _analyze_chunk(self, chunk: np.ndarray, prev_ts: Optional[float]) -> AudioState:
        """一块音频的信号处理：回声消除 → VAD → 特征。有状态，只在 DSP 线程里跑。"""
        chunk = self._cancel_echo(chunk)
        vad_state = self._vad.process_frame(chunk)
        state = extract_audio_features(chunk, vad_state, prev_ts, self.config.sample_rate)
        state.echo_cancelled = self._aec_cancelled
        state.echo_suppression_db = self._aec_db
        return state

    async def _process_chunk(self, chunk: np.ndarray) -> None:
        """Update VAD + features and invoke registered callbacks.

        信号处理放进专用线程，**不在事件循环里算**：这条循环每 100ms 来一块，而事件循环同时在
        服务面板 / 感知帧 / 对话流。AEC 首块要现 import numpy/scipy 并建频域滤波器（真机 3.3 秒，
        同一时刻到达的请求全部跟着慢），之后每块的 FFT 与 VAD 也都在抢同一个线程。
        回调仍回到事件循环里调 —— 订阅方（语音循环、常驻感知）都假定自己在循环线程上。
        """
        now = time.monotonic()
        state = await asyncio.get_running_loop().run_in_executor(
            self._dsp_pool(), self._analyze_chunk, chunk, self._last_update_ts
        )
        self._last_update_ts = now
        self._latest_state = state
        self._quality = SignalQuality.ok(freshness_ms=(time.monotonic() - now) * 1000.0)
        for cb in list(self._callbacks):
            try:
                cb(state, self._quality)
            except Exception as exc:
                logger.debug("Audio callback error: %s", exc)

    # ------------------------------------------------------------------
    # Async generator interface
    # ------------------------------------------------------------------

    async def stream(self) -> AsyncIterator:
        """Yield (AudioState, SignalQuality) tuples as they arrive."""
        states: asyncio.Queue = asyncio.Queue(maxsize=50)

        def _enqueue(state: AudioState, quality: SignalQuality) -> None:
            try:
                states.put_nowait((state, quality))
            except asyncio.QueueFull:
                pass

        self.add_callback(_enqueue)
        task = asyncio.create_task(self.run())
        try:
            while not task.done() or not states.empty():
                try:
                    yield await asyncio.wait_for(states.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    if task.done():
                        break
        finally:
            self.stop()
            await task


# ---------------------------------------------------------------------------
# 进程级共享采集：一路物理麦克风流，多方订阅
# ---------------------------------------------------------------------------
# 此前 AudioIngestPipeline 被实例化两次 —— 一次在常驻感知 bus 启动里，一次在
# AudioCaptureService 内部（语音循环用）—— 于是**同一个麦克风开了两路
# sd.InputStream**。两路流各自跑 AEC/特征提取，CPU 翻倍；更糟的是不同后端
# （Windows MME/WASAPI 独占）下第二路常常直接打不开，表现为"语音循环好好的，
# 常驻感知却永远听不到声音"（或反过来），而现场只看得到一句设备打开失败。
#
# 收口：本模块提供进程级共享实例，采集只发生一次，两个消费方都往它上面挂回调
# （add_callback 本就是扇出的）。引用计数保证"一方停了不把另一方的耳朵也关掉"。
_shared_lock = _threading.Lock()
_shared_pipeline: Optional["AudioIngestPipeline"] = None
_shared_refs: int = 0


def get_shared_audio_pipeline(config: Optional[AudioIngestConfig] = None) -> "AudioIngestPipeline":
    """取进程级共享采集管线（首个调用方的配置生效）。

    后续调用方若要求了**实质不同**的采样率/设备，如实记 WARNING 并沿用既有实例：
    一个进程只有一副耳朵，静默改配置比沿用更危险（会让先接入的一方的判据错位）。
    """
    global _shared_pipeline  # noqa: PLW0603
    with _shared_lock:
        if _shared_pipeline is None:
            _shared_pipeline = AudioIngestPipeline(config=config)
            return _shared_pipeline
        if config is not None:
            cur = _shared_pipeline.config
            if (config.sample_rate, config.device) != (cur.sample_rate, cur.device):
                logger.warning(
                    "共享麦克风采集已按 sr=%s device=%s 启动，本次请求的 sr=%s device=%s 被忽略"
                    "（一个进程只有一副耳朵；如需不同参数请显式另建实例）",
                    cur.sample_rate,
                    cur.device,
                    config.sample_rate,
                    config.device,
                )
        return _shared_pipeline


def acquire_shared_audio_pipeline(config: Optional[AudioIngestConfig] = None) -> "AudioIngestPipeline":
    """取共享管线并 +1 引用（与 release_shared_audio_pipeline 配对）。"""
    global _shared_refs  # noqa: PLW0603
    pipeline = get_shared_audio_pipeline(config)
    with _shared_lock:
        _shared_refs += 1
    return pipeline


def release_shared_audio_pipeline() -> None:
    """释放一次引用；降到 0 才真正停流（否则会把另一方的耳朵一起关掉）。"""
    global _shared_refs  # noqa: PLW0603
    with _shared_lock:
        if _shared_refs > 0:
            _shared_refs -= 1
        if _shared_refs > 0 or _shared_pipeline is None:
            return
        pipeline = _shared_pipeline
    pipeline.stop()


def shared_audio_pipeline_refcount() -> int:
    """当前共享采集的订阅方数量（可观测/诊断用）。"""
    with _shared_lock:
        return _shared_refs


def reset_shared_audio_pipeline() -> None:
    """测试专用重置入口，生产无调用方是设计如此。"""
    global _shared_pipeline, _shared_refs  # noqa: PLW0603
    with _shared_lock:
        _shared_pipeline = None
        _shared_refs = 0
