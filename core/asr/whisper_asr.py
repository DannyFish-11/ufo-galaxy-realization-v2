"""
core.asr.whisper_asr — 本地语音识别（faster-whisper）
========================================================
借鉴: faster-whisper (CTranslate2加速的Whisper)
功能: 麦克风音频 → 文字

依赖:
    pip install faster-whisper

硬件要求（模型大小选择）:
    - tiny (39M)   : ~1GB VRAM, 最快, 准确率最低
    - base (74M)   : ~1GB VRAM, 较快
    - small (244M) : ~2GB VRAM, 平衡
    - medium (769M): ~5GB VRAM, 较准
    - large (1550M): ~10GB VRAM, 最准
"""

from __future__ import annotations

import difflib
import logging
import os
from typing import Optional

import numpy as np

logger = logging.getLogger("Galaxy.ASR")

# 繁体→简体转换器(opencc):懒加载、进程级缓存。未装 opencc 时为 None、退化为不转换。
_opencc_converter = None
_opencc_tried = False


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _to_simplified(text: str) -> str:
    """把可能的繁体中文转成简体。装了 opencc 就【确保】转换,否则原样返回。"""
    global _opencc_converter, _opencc_tried
    if not _opencc_tried:
        _opencc_tried = True
        try:
            import opencc  # opencc-python-reimplemented

            _opencc_converter = opencc.OpenCC("t2s")  # Traditional → Simplified
        except Exception as exc:  # noqa: BLE001
            logger.info("opencc 不可用,繁→简仅靠 initial_prompt 偏置(pip install opencc-python-reimplemented): %s", exc)
            _opencc_converter = None
    if _opencc_converter is not None:
        try:
            return _opencc_converter.convert(text)
        except Exception:  # noqa: BLE001
            return text
    return text


def _is_the_prompt(text: str, prompt: str) -> bool:
    return difflib.SequenceMatcher(None, text, prompt).ratio() > 0.7


def _cached(size: str, root: Optional[str]) -> bool:
    """这个模型本机已经有了吗(不联网,只看缓存)。"""
    try:
        from faster_whisper.utils import download_model

        download_model(size, local_files_only=True, cache_dir=root)
        return True
    except Exception:  # noqa: BLE001 — 没缓存 / 版本不同:当成「要下载」,只是多说一句
        return False


class WhisperASR:
    """本地ASR引擎（faster-whisper）

    支持的模型大小（按显存需求）:
    - tiny (39M)   : ~1GB VRAM, 最快, 准确率最低
    - base (74M)   : ~1GB VRAM, 较快
    - small (244M) : ~2GB VRAM, 平衡
    - medium (769M): ~5GB VRAM, 较准
    - large (1550M): ~10GB VRAM, 最准

    自动选择策略:
    - VRAM > 8GB  → medium
    - VRAM > 4GB  → small
    - VRAM > 2GB  → base
    - 否则         → tiny

    使用示例::

        asr = WhisperASR(model_size="small")
        audio = np.random.randn(16000).astype(np.float32)
        text = asr.transcribe(audio, sample_rate=16000, language="zh")
    """

    # 默认模型缓存目录
    DEFAULT_MODEL_DIR: Optional[str] = None

    def __init__(
        self,
        model_size: Optional[str] = None,
        model_dir: Optional[str] = None,
        device: Optional[str] = None,
        compute_type: Optional[str] = None,
    ) -> None:
        """初始化Whisper ASR引擎。

        Args:
            model_size: 模型大小 (tiny/base/small/medium/large)，None则自动选择。
            model_dir: 模型下载/缓存目录，None则使用默认路径。
            device: 计算设备 ("cuda"/"cpu")，None则自动检测。
            compute_type: 计算类型 ("float16"/"int8")，None则自动选择。
        """
        self.model = None
        self.model_size = model_size
        self.model_dir = model_dir or self.DEFAULT_MODEL_DIR
        self._device_override = device
        self._compute_type_override = compute_type
        self._load_model()

    def _load_model(self) -> None:
        """加载模型（自动选择大小和设备）"""
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise ImportError(
                "faster-whisper is not installed. " "Install it with: pip install faster-whisper"
            ) from exc

        if not self.model_size:
            self.model_size = self._auto_select_model()

        # 下载源可靠化(所有者 Windows 真机日志:hf-mirror.com HEAD 3s 超时 ×
        # 指数重试 5 次 × 多个模型文件,控制台刷屏、启动被拖住)——加载前先做
        # ≤2s 的源健康探测,在 hf-mirror.com / huggingface.co 间择优;全不可达
        # 则 local_files_only=True 只用本地缓存:已缓存照常加载,未缓存快速失败,
        # 由上层(start_voice_interaction)诚实降级,而不是让重试刷屏阻塞启动。
        _hf_ok = True
        try:
            from core.hf_endpoint import pick_endpoint

            _hf_ok = bool(pick_endpoint())
        except Exception:  # 探测模块不可用 → 保守沿用旧默认(不改变行为)
            if not os.environ.get("HF_ENDPOINT"):
                os.environ["HF_ENDPOINT"] = os.environ.get("GALAXY_HF_ENDPOINT", "").strip() or "https://hf-mirror.com"

        # 固定缓存到项目 runtime/whisper_models/，避免重复下载
        if not self.model_dir:
            import pathlib

            _proj = pathlib.Path(__file__).parent.parent.parent
            self.model_dir = str(_proj / "runtime" / "whisper_models")
            pathlib.Path(self.model_dir).mkdir(parents=True, exist_ok=True)

        # compute_type: float16 (GPU) / int8 (CPU/低VRAM)
        device = self._device_override
        compute_type = self._compute_type_override

        if device is None:
            from core.gpu_probe import cuda_ready

            device = "cuda" if cuda_ready() else "cpu"

        if compute_type is None:
            compute_type = "float16" if device == "cuda" else "int8"

        # 加载模型参数
        load_kwargs = {
            "device": device,
            "compute_type": compute_type,
        }
        if self.model_dir:
            load_kwargs["download_root"] = self.model_dir
            # 源不可达时只用本地缓存(见上):有缓存正常加载;无缓存快速报错降级。
            load_kwargs["local_files_only"] = not _hf_ok

        if not load_kwargs.get("local_files_only") and not _cached(self.model_size, self.model_dir):
            from core.hf_endpoint import announce_first_download

            announce_first_download(f"语音识别模型 Whisper {self.model_size}")
        self.model = WhisperModel(self.model_size, **load_kwargs)
        self._device = device
        self._compute_type = compute_type
        logger.info(
            "Whisper ASR loaded: model=%s, device=%s, compute_type=%s",
            self.model_size,
            device,
            compute_type,
        )

    def _auto_select_model(self) -> str:
        """根据硬件自动选择模型大小。

        Returns:
            最适合当前硬件的模型大小字符串。
        """
        try:
            from core.gpu_probe import cuda_ready

            if cuda_ready():
                import torch

                vram_mb = torch.cuda.get_device_properties(0).total_memory // (1024 * 1024)
                logger.debug("Detected VRAM: %d MB", vram_mb)
                if vram_mb > 10000:
                    return "medium"
                if vram_mb > 5000:
                    return "small"
                if vram_mb > 2000:
                    return "base"
                return "tiny"
        except ImportError:
            logger.debug("torch not available for VRAM detection")
        except Exception as exc:
            logger.debug("VRAM detection failed: %s", exc)
        return "base"  # 默认: 无GPU时选base，平衡速度和精度

    def transcribe(
        self,
        audio_np: np.ndarray,
        sample_rate: int = 16000,
        language: str = "zh",
        **kwargs,
    ) -> str:
        """音频numpy数组 → 文字。

        Args:
            audio_np: 音频样本numpy数组 (float32)。
            sample_rate: 音频采样率 (Hz)，默认16000。
            language: 语言代码，默认"zh"（中文）。
            **kwargs: 传递给 model.transcribe 的额外参数。

        Returns:
            识别到的文字字符串。
        """
        if self.model is None:
            raise RuntimeError("Whisper model not loaded")

        # 确保音频是 float32 且采样率正确
        if audio_np.dtype != np.float32:
            audio_np = audio_np.astype(np.float32)

        # 标准化音频范围到 [-1, 1]（如果不在范围内）
        max_val = np.max(np.abs(audio_np))
        if max_val > 1.0:
            audio_np = audio_np / max_val

        # 默认VAD参数
        transcribe_kwargs = {
            "language": language,
            # 修复(真机反馈:VAD 增益问题解决后"检测到说话但没转写出文字"仍会出现)——
            # 送到这里的音频已经过 core.multimodal.vad 的能量/自适应噪声门限筛过一遍,
            # 只有判定为"说话"的块才会被缓冲送来。faster-whisper 自带的第二层 Silero
            # VAD(vad_filter=True)会在这段已经筛过、往往短促而偏安静的语音上再判一次,
            # 经常把它当静音又滤掉一遍,segments 变空、返回空字符串——两层 VAD 互相拆台。
            # 默认关掉这层重复过滤;GALAXY_ASR_VAD_FILTER=1 可显式重新打开(比如上游换成
            # 更宽松的自定义 VAD、确实想再加一层保险时)。
            "vad_filter": _env_bool("GALAXY_ASR_VAD_FILTER", False),
            "vad_parameters": {"min_silence_duration_ms": 500},
            # 短语音指令逐句独立:不拿上一段做条件,显著减少跨片段的幻觉/重复
            # (真机反馈"识别得不清楚"的一大来源)。
            "condition_on_previous_text": False,
        }
        # 中文:Whisper 对普通话常吐【繁体】。用简体 initial_prompt 把输出偏置到简体、
        # 顺带给点上下文提升准确度;GALAXY_ASR_INITIAL_PROMPT 可覆盖。
        if str(language).lower().startswith("zh"):
            transcribe_kwargs.setdefault(
                "initial_prompt",
                os.environ.get("GALAXY_ASR_INITIAL_PROMPT", "以下是普通话的句子。"),
            )
        transcribe_kwargs.update(kwargs)

        segments, info = self.model.transcribe(audio_np, **transcribe_kwargs)
        text = " ".join([s.text for s in segments]).strip()
        prompt = transcribe_kwargs.get("initial_prompt") or ""
        if text and prompt and _is_the_prompt(text, prompt):
            # 声音短或轻时它会把提示语当成听到的话吐出来。不给提示语再听一次,听不出就是听不出
            segments, info = self.model.transcribe(audio_np, **{**transcribe_kwargs, "initial_prompt": None})
            text = " ".join([s.text for s in segments]).strip()

        # 繁体→简体兜底:initial_prompt 偏置不总生效;装了 opencc 就【确保】输出简体
        # (pip install opencc-python-reimplemented)。没装则仅靠上面的偏置。
        if text and str(language).lower().startswith("zh"):
            text = _to_simplified(text)

        logger.debug(
            "ASR result: language=%s, probability=%.2f, text='%s'",
            info.language,
            info.language_probability,
            text[:100],
        )
        return text

    @property
    def is_loaded(self) -> bool:
        """模型是否已加载。"""
        return self.model is not None

    @property
    def device(self) -> str:
        """当前使用的计算设备。"""
        return getattr(self, "_device", "unknown")

    @property
    def compute_type(self) -> str:
        """当前使用的计算类型。"""
        return getattr(self, "_compute_type", "unknown")

    def reload(self, model_size: Optional[str] = None) -> None:
        """重新加载模型（可切换大小）。

        Args:
            model_size: 新的模型大小，None则保持当前大小。
        """
        import gc  # M9 fixed

        if model_size:
            self.model_size = model_size
        self.model = None
        gc.collect()  # M9 fixed: force Python GC
        try:
            from core.gpu_probe import cuda_ready

            if cuda_ready():
                import torch  # M9 fixed

                torch.cuda.empty_cache()  # M9 fixed: clear GPU memory cache
                logger.info("GPU cache cleared after model unload")
        except ImportError:
            pass
        self._load_model()

    def __repr__(self) -> str:
        return f"WhisperASR(model_size={self.model_size}, " f"device={self.device}, compute_type={self.compute_type})"
