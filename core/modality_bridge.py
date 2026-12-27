"""core/modality_bridge.py — 能力驱动的多模态 IO 桥接（听 / 说）
================================================================

把 core.model_catalog 的"有效 IO"落到实处：上层（ambient loop / voice loop）
不再写死"某模型能不能听/说"，而是问本模块——**当前档位**该走原生还是桥接。

  听 (audio_in):
    native      —— 当前档位有模型原生理解音频，且服务层确实能把音频喂进去
    asr_bridge  —— 否则用 faster-whisper 把音频转文字，再当文本喂给模型

  说 (audio_out):
    native      —— 当前档位有模型原生合成语音
    tts_bridge  —— 否则用 edge-tts 合成

服务层现实
----------
即便模型本身支持音频（如 MiniCPM-o），Ollama 的 /api/chat 目前并没有标准的
音频输入字段（只有 images）。因此"原生听"是否真能生效，还取决于**服务路径**是否
把音频管道接通。用 ``GALAXY_NATIVE_AUDIO`` 显式门控：默认关（Ollama 路径走 ASR 桥，
这是笔记本上真正能用的），将来上了真正的全模态服务（vLLM-Omni / MiniCPM-o server）
再打开。这样"能力声明"（catalog）与"服务现实"（本门控）解耦，不自欺。
"""

from __future__ import annotations

import base64
import logging
import os
import threading
from typing import Optional

logger = logging.getLogger("Galaxy.ModalityBridge")


def _native_audio_serving_enabled() -> bool:
    """服务层是否真的能喂原生音频。默认关（Ollama 不支持音频输入）。

    收口:统一读 core.modality_capability 的门控,不再各处各自读环境变量。
    """
    try:
        from core.modality_capability import _native_audio_serving_enabled as _gate

        return _gate()
    except Exception:  # noqa: BLE001
        return str(os.getenv("GALAXY_NATIVE_AUDIO", "")).strip().lower() in ("1", "true", "yes", "on")


def resolve_audio_out() -> str:
    """当前档位的说通路：native / tts_bridge。委托统一协商层,映射回历史返回值。"""
    try:
        from core.modality_capability import negotiate

        return "native" if negotiate().audio_out.mode == "native" else "tts_bridge"
    except Exception as exc:  # noqa: BLE001
        logger.debug("resolve_audio_out 回退 tts_bridge: %s", exc)
    return "tts_bridge"


# ── 视频（看/抽帧）：连续视频 → 视觉路 ─────────────────────────────────────────
# 抽帧默认帧率(env 可覆盖)。native 连续视频送更密的帧;frames_bridge 只抽稀疏
# 静帧喂静态视觉(当前档位有视觉但无原生视频);unavailable 不抽(连静态视觉都没有)。
_VIDEO_FPS_NATIVE = float(os.getenv("GALAXY_VIDEO_FPS_NATIVE", "") or 4.0)
_VIDEO_FPS_BRIDGE = float(os.getenv("GALAXY_VIDEO_FPS_BRIDGE", "") or 1.0)


def resolve_video_in() -> str:
    """当前档位的视频通路：native / frames_bridge / unavailable。委托统一协商层。

    - native        —— GALAXY_NATIVE_VIDEO 开 + 模型原生吃连续视频
    - frames_bridge —— 有静态视觉、无原生视频 → 抽帧当静态图喂视觉(当前笔记本现实)
    - unavailable   —— 当前档位连静态视觉都没有 → 抽帧毫无意义,不该抽
    """
    try:
        from core.modality_capability import negotiate

        mode = negotiate().video_in.mode
        if mode == "native":
            return "native"
        if mode == "bridge":
            return "frames_bridge"
        return "unavailable"
    except Exception as exc:  # noqa: BLE001
        logger.debug("resolve_video_in 回退 frames_bridge: %s", exc)
    return "frames_bridge"


def resolve_video_sampling(requested_fps: Optional[float] = None):
    """把 video_in 三态落成【抽帧决策】：返回 (should_sample, fps, mode)。

    上层视频抽帧循环(vision_sampler 等)据此自适配、零 per-model 分支:
      - unavailable    → (False, 0.0, mode):当前档位没有视觉,直接别抽,省算力;
      - frames_bridge  → (True, 稀疏 fps, mode):抽静帧喂静态视觉(今天真能用的);
      - native         → (True, 更密 fps, mode):模型吃连续视频,送更密的帧。
    显式 requested_fps>0 时优先尊重调用方(硬要某帧率),否则按 mode 取默认帧率。
    """
    mode = resolve_video_in()
    if mode == "unavailable":
        return (False, 0.0, mode)
    if requested_fps is not None and requested_fps > 0:
        return (True, float(requested_fps), mode)
    fps = _VIDEO_FPS_NATIVE if mode == "native" else _VIDEO_FPS_BRIDGE
    return (True, fps, mode)


# ── ASR 桥：base64 音频 → 文字 ────────────────────────────────────────────────
_asr_singleton = None
_asr_lock = threading.Lock()
_asr_failed = False  # 一旦初始化失败就不再反复尝试（缺 faster-whisper 等）


def _try_sensevoice():
    """离线中文首选:SenseVoiceSmall(非自回归,CPU 快十几倍,中文 CER<5%)。"""
    try:
        from core.asr.sensevoice_asr import SenseVoiceASR

        eng = SenseVoiceASR()
        return eng if eng.available() else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("SenseVoice ASR 不可用: %s", exc)
        return None


def _try_whisper():
    """兜底:faster-whisper。轻量优先——ambient 转写要快,tiny/base 足够抓关键词。"""
    try:
        from core.asr.whisper_asr import WhisperASR

        size = os.getenv("GALAXY_AMBIENT_ASR_SIZE", "base")
        return WhisperASR(model_size=size)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Whisper ASR 不可用: %s", exc)
        return None


def _get_asr():
    global _asr_singleton, _asr_failed
    if _asr_singleton is not None or _asr_failed:
        return _asr_singleton
    with _asr_lock:
        if _asr_singleton is None and not _asr_failed:
            # 引擎选择:GALAXY_ASR_ENGINE = auto(默认,中文 CPU 首选 SenseVoice,
            # 缺包退 Whisper) | sensevoice | whisper。装了 funasr 即自动升级到 SenseVoice。
            choice = os.getenv("GALAXY_ASR_ENGINE", "auto").strip().lower()
            if choice == "whisper":
                _asr_singleton = _try_whisper()
            elif choice == "sensevoice":
                _asr_singleton = _try_sensevoice() or _try_whisper()
            else:  # auto
                _asr_singleton = _try_sensevoice() or _try_whisper()
            if _asr_singleton is None:
                logger.debug("ASR 初始化失败,听将降级为'有声音但未转写'")
                _asr_failed = True
            else:
                logger.info("ASR 引擎: %s", type(_asr_singleton).__name__)
    return _asr_singleton


_asr_warming = False
_asr_warm_logged = False


def asr_state() -> str:
    """听写引擎此刻的状态（不会触发加载）：``ready`` / ``warming`` / ``failed`` / ``cold``。"""
    if _asr_singleton is not None:
        return "ready"
    if _asr_failed:
        return "failed"
    return "warming" if _asr_warming else "cold"


def warm_asr_in_background() -> None:
    """在后台线程里把听写引擎加载一次（首次要下载模型，可能几分钟）。已就绪 / 已在加载就什么也不做。"""
    global _asr_warming
    if asr_state() != "cold":
        return
    _asr_warming = True

    def _warm() -> None:
        global _asr_warming
        try:
            _get_asr()
        finally:
            _asr_warming = False

    threading.Thread(target=_warm, daemon=True, name="asr-warmup").start()


def can_listen_now() -> bool:
    """这一拍能不能**马上**转写：原生听的后端在线，或听写引擎已就绪。

    引擎还在准备（首次要下载约百兆的模型）时返回 ``False``，并保证它在后台加载。调用方据此直接放弃这一拍的转写，
    而不是丢一个线程进去等：常驻注意力循环以前每拍都 ``to_thread(transcribe_b64)``，下载那几分钟里每一拍
    都在线程池里多占一个线程（等同一把锁），到期限（45 秒）才被取消 —— 屏幕上是「转写 45 秒没有回应」，
    线程池却被一直占着，别的 ``to_thread`` 调用跟着变慢。
    """
    global _asr_warm_logged
    try:
        from core.native_modal import get_active_backend

        if get_active_backend() is not None:
            return True
    except Exception:  # noqa: BLE001
        pass
    state = asr_state()
    if state == "ready":
        return True
    if state == "failed":
        return False  # 引擎起不来：转写本来就返回 None，别再丢线程进去
    warm_asr_in_background()
    if not _asr_warm_logged:
        _asr_warm_logged = True
        logger.info("听写引擎还在准备（首次使用要下载模型，需要几分钟）—— 这几拍不带声音内容，准备好后自动恢复。")
    return False


def _decode_audio_to_pcm(audio_bytes: bytes, rate: int = 16000):
    """任意容器(webm/opus/wav…)的音频字节 → float32 单声道 numpy 数组。

    用 PyAV 解码+重采样；失败返回 None。
    """
    try:
        import io

        import av
        import numpy as np

        container = av.open(io.BytesIO(audio_bytes))
        resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=rate)
        samples = []

        def _collect(rframes) -> None:
            # PyAV 版本差异:resample() 可能返回单个 AudioFrame 或帧列表。统一处理。
            if rframes is None:
                return
            if not isinstance(rframes, (list, tuple)):
                rframes = [rframes]
            for rframe in rframes:
                if rframe is None:
                    continue
                arr = rframe.to_ndarray()  # shape (1, n) int16
                samples.append(arr.reshape(-1))

        for frame in container.decode(audio=0):
            _collect(resampler.resample(frame))
        # 关键:冲刷重采样器内部缓冲——否则每段音频结尾几十毫秒(可能是最后一个词)
        # 被静默丢弃,Whisper 根本看不到。
        try:
            _collect(resampler.resample(None))
        except Exception:  # noqa: BLE001 — 个别版本不支持 flush,忽略
            pass

        if not samples:
            return None
        pcm = np.concatenate(samples).astype(np.float32) / 32768.0
        return pcm
    except Exception as exc:  # noqa: BLE001
        logger.debug("音频解码失败: %s", exc)
        return None


def _pcm_to_wav_b64(audio_np, sample_rate: int) -> Optional[str]:
    """float32 [-1,1] 单声道 PCM → base64 的 16-bit WAV。

    原生后端的 ``understand_audio`` 收的是 base64 的**容器化**音频,而语音循环手里是裸
    PCM(numpy)。WAV 是最省事的容器:标准库 ``wave`` 就能封,不引入任何依赖,也不需要
    PyAV 那条重编码路径。
    """
    try:
        import io
        import wave

        import numpy as np

        arr = np.asarray(audio_np)
        if arr.size == 0:
            return None
        # float32 [-1,1] → int16。先夹紧,避免溢出回绕把削顶变成刺耳的爆音。
        if arr.dtype.kind == "f":
            arr = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
        else:
            arr = arr.astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(int(sample_rate))
            wf.writeframes(arr.tobytes())
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as exc:  # noqa: BLE001 —— 封装失败只该导致回落,不该中断这句话
        logger.debug("PCM 封 WAV 失败(回落 ASR): %s", exc)
        return None


def wav_b64_of(audio_b64: str, mime: str) -> Optional[str]:
    """任意容器的 base64 音频 → base64 的 WAV。全模态服务只保证认得 WAV(浏览器录的是 webm)。"""
    if "wav" in (mime or "").lower():
        return audio_b64 or None
    try:
        pcm = _decode_audio_to_pcm(base64.b64decode(audio_b64))
    except ValueError:
        return None
    return None if pcm is None else _pcm_to_wav_b64(pcm, 16000)


def transcribe_pcm(
    audio_np,
    *,
    sample_rate: int = 16000,
    language: str = "zh",
    fallback=None,
) -> Optional[str]:
    """裸 PCM(numpy float32)→ 文字。**原生优先,失败回落 ASR。**

    为什么需要这个入口
    ------------------
    ``transcribe_b64()`` 是本模块指定的"听的收口",它已经正确地"先让全模态模型自己听懂,
    不行再 Whisper"。但它收的是 base64 容器化音频,而 ``core/voice_loop.py`` 手里是裸
    PCM —— 于是语音循环**绕过了收口**,直接 ``self.asr.transcribe(audio_np, ...)``。

    后果是切到全模态的档之后,说是原生、听却永远是 Whisper,而且没有任何报错。

    Args:
        fallback: 回落用的转写函数 ``(audio_np, sample_rate, language) -> str``。
            调用方(如 voice_loop)传自己那个已按 ``model_size`` 配好的 ASR 实例进来,
            这样接上原生只是在**前面加一次尝试**,既有行为一字不改;不传则用本模块的单例。

    Returns:
        文字;都拿不到时返回 None(与 ``transcribe_b64`` 一致 —— 听不清是预期情形)。
    """
    if audio_np is None:
        return None

    # 1) 原生听:让全模态模型自己听懂这段音频
    try:
        from core.native_modal import get_active_backend

        be = get_active_backend()
        if be is not None:
            wav_b64 = _pcm_to_wav_b64(audio_np, sample_rate)
            if wav_b64:
                native_text = be.understand_audio(wav_b64, mime="audio/wav", language=language)
                if native_text and native_text.strip():
                    return native_text.strip()
                # 原生返回空 → 回落 ASR,不静默丢句(与 transcribe_b64 同一约定)
    except Exception as exc:  # noqa: BLE001
        logger.debug("原生听不可用,回落 ASR: %s", exc)

    # 2) 回落:调用方的 ASR 优先,其次本模块单例
    try:
        if fallback is not None:
            return (fallback(audio_np, sample_rate, language) or "").strip() or None
        asr = _get_asr()
        if asr is None:
            return None
        return (asr.transcribe(audio_np, sample_rate=sample_rate, language=language) or "").strip() or None
    except Exception as exc:  # noqa: BLE001
        logger.debug("转写失败: %s", exc)
        return None


def transcribe_quickly(pcm16: bytes, sample_rate: int) -> Optional[str]:
    """实时对话里人那一句的听写:只用已经就绪的本机引擎,不排队等它下载。没就绪返回 None,没听清返回空串。

    不去问全模态服务:它这时正忙着听和答,再塞一次请求会拖慢它开口。
    """
    if asr_state() != "ready":
        warm_asr_in_background()
        return None
    import numpy as np

    pcm = np.frombuffer(pcm16, dtype="<i2").astype(np.float32) / 32768.0
    try:
        return (_get_asr().transcribe(pcm, sample_rate=sample_rate, language="zh") or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.debug("转写失败: %s", exc)
        return None


def transcribe_b64(audio_b64: str, *, mime: str = "audio/webm", language: str = "zh") -> Optional[str]:
    """base64 音频 → 文字（听的实现）。任何环节不可用则返回 None（优雅降级）。

    收口:B 档原生后端激活时,优先让【全模态模型自己听懂】音频(而非 Whisper 转写)
    ——这是"原生听"落到消费文本的循环上的形态。server 不可达/失败则回落 Whisper,
    绝不因原生失败而丢掉这段音频。A 档(无原生后端)直接走 Whisper,行为不变。
    """
    if not audio_b64:
        return None
    try:
        from core.native_modal import get_active_backend

        be = get_active_backend()
        if be is not None:
            native_text = be.understand_audio(audio_b64, mime=mime, language=language)
            if native_text:
                return native_text
            # 原生返回空 → 回落 Whisper,不静默丢句
    except Exception as exc:  # noqa: BLE001
        logger.debug("原生听不可用,回落 Whisper: %s", exc)
    asr = _get_asr()
    if asr is None:
        return None
    try:
        raw = base64.b64decode(audio_b64)
    except Exception:  # noqa: BLE001
        return None
    pcm = _decode_audio_to_pcm(raw)
    if pcm is None or len(pcm) == 0:
        return None
    try:
        text = asr.transcribe(pcm, sample_rate=16000, language=language)
        return (text or "").strip() or None
    except Exception as exc:  # noqa: BLE001
        logger.debug("转写失败: %s", exc)
        return None
