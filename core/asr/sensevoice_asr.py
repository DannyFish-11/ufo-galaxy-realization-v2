"""core/asr/sensevoice_asr.py — 离线中文语音识别（SenseVoiceSmall / FunASR）
================================================================================

A 档(无卡/离线)的"听"首选。SenseVoiceSmall 是非自回归模型:一次前向出结果,
CPU 上比 Whisper 快十几倍;中文 CER<5%,onnx 量化版仅 ~242MB,还支持中/英/粤/日/韩。
相较仓库原有的 faster-whisper(自回归、偏英文),它才是 CPU 中文场景的对的工具。

接口与 :class:`core.asr.whisper_asr.WhisperASR` 对齐(``transcribe(audio_np,
sample_rate, language) -> str`` + ``is_loaded``),因此能被 ``modality_bridge._get_asr``
直接当作 Whisper 的替代/首选。

两种跑法,先用轻的::

    pip install sherpa-onnx   # 默认:不带 torch,几十 MB;首次使用自动下载约 230 MB 的模型
    pip install funasr        # 阿里达摩院语音工具包,要 torch;装了、上面那个不行时用它

下载走 ``core.hf_endpoint`` 挑出来的源(可用 GALAXY_HF_ENDPOINT / 国内镜像加速)。

缺包/加载失败时**优雅降级**(available()=False,transcribe 返回 ""),绝不抛出——
选择器据此自动回退到 Whisper。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Optional

logger = logging.getLogger("Galaxy.ASR.SenseVoice")

_DEFAULT_MODEL = "iic/SenseVoiceSmall"
#: 同一个模型,导出成 sherpa-onnx 用的样子(int8)。
_SHERPA_REPO = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
_SHERPA_FILES = ("model.int8.onnx", "tokens.txt")

# SenseVoice 识别输出里夹带的富文本标记(<|zh|><|NEUTRAL|><|Speech|>…),清洗掉只留正文。
_RICH_TAG = re.compile(r"<\|[^|]*\|>")


class SenseVoiceASR:
    """离线 SenseVoiceSmall ASR。接口对齐 WhisperASR(transcribe/is_loaded)。"""

    def __init__(
        self,
        model: Optional[str] = None,
        device: Optional[str] = None,
    ) -> None:
        # 模型 id:默认 modelscope 的 iic/SenseVoiceSmall;可用 GALAXY_SENSEVOICE_MODEL 覆盖
        # (如 HF 的 FunAudioLLM/SenseVoiceSmall)。
        # 空串回落到默认:该键已登记进面板,清空输入框写回的是空串而非未设。
        self.model_name = model or os.getenv("GALAXY_SENSEVOICE_MODEL", "").strip() or _DEFAULT_MODEL
        self._device_override = device
        self.model = None
        self._sherpa = False  # self.model 是 sherpa-onnx 的识别器,不是 funasr 的
        self._load_failed = False
        self._device = "cpu"
        if not self._load_sherpa():
            self._load_model()

    def _load_sherpa(self) -> bool:
        """不带 torch 的那种跑法。模型填的是别的 id 时不接手,照旧交给 funasr;填的是放着那两个文件的目录就直接用。"""
        here = os.path.isdir(self.model_name)
        if not here and self.model_name != _DEFAULT_MODEL:
            return False
        try:
            import sherpa_onnx

            if here:
                model, tokens = (os.path.join(self.model_name, f) for f in _SHERPA_FILES)
            else:
                model, tokens = self._fetch_sherpa()
            self.model = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=model, tokens=tokens, num_threads=min(4, os.cpu_count() or 1), language="auto", use_itn=True
            )
        except Exception as exc:  # noqa: BLE001 — 没装、下不来、载不进:换 funasr
            logger.info("SenseVoice(sherpa-onnx)不可用: %s", exc)
            return False
        self._sherpa = True
        logger.info("SenseVoice ASR loaded: sherpa-onnx, CPU")
        return True

    @staticmethod
    def _fetch_sherpa() -> list:
        """模型文件在本机哪儿:下载过就用下载过的(断网也行),没有才去下。"""
        from huggingface_hub import hf_hub_download

        try:
            return [hf_hub_download(repo_id=_SHERPA_REPO, filename=f, local_files_only=True) for f in _SHERPA_FILES]
        except Exception:  # noqa: BLE001 — 本机还没有
            from core.hf_endpoint import announce_first_download, pick_endpoint

            if not pick_endpoint():
                raise RuntimeError("模型还没下载,下载源现在连不上") from None
            announce_first_download("听写模型 SenseVoice(约 230 MB)")
            return [hf_hub_download(repo_id=_SHERPA_REPO, filename=f) for f in _SHERPA_FILES]

    def _load_model(self) -> None:
        try:
            from funasr import AutoModel  # 延迟 import:仅装了 funasr 才可用
        except Exception as exc:  # noqa: BLE001
            logger.info("SenseVoice 不可用(需 pip install funasr): %s", exc)
            self._load_failed = True
            return

        device = self._device_override
        if device is None:
            try:
                import torch

                device = "cuda" if torch.cuda.is_available() else "cpu"
            except Exception:  # noqa: BLE001
                device = "cpu"

        # 下载源:交给 core.hf_endpoint 这个**唯一权威**去探测择优并写回 HF_ENDPOINT。
        # 此前这里自己把 GALAXY_HF_ENDPOINT 原样塞进 HF_ENDPOINT,绕过了探测 ——
        # 镜像不通时 huggingface_hub 会对每个文件退避重试 5 次刷屏,那正是
        # core/hf_endpoint.py 的 docstring 里写着要消灭的事(whisper_asr 已这么接)。
        try:
            from core.hf_endpoint import pick_endpoint

            pick_endpoint()
        except Exception:  # 探测模块不可用 → 保守沿用旧默认(不改变行为)
            if not os.environ.get("HF_ENDPOINT"):
                os.environ["HF_ENDPOINT"] = os.environ.get("GALAXY_HF_ENDPOINT", "").strip() or "https://hf-mirror.com"

        try:
            self.model = AutoModel(
                model=self.model_name,
                device=device,
                disable_update=True,  # 别每次联网检查更新,离线可用
            )
            self._device = device
            logger.info("SenseVoice ASR loaded: model=%s device=%s", self.model_name, device)
        except Exception as exc:  # noqa: BLE001
            logger.info("SenseVoice 加载失败(降级为 Whisper): %s", exc)
            self._load_failed = True

    def available(self) -> bool:
        return self.model is not None and not self._load_failed

    @property
    def is_loaded(self) -> bool:
        return self.model is not None

    def transcribe(
        self,
        audio_np,
        sample_rate: int = 16000,
        language: str = "zh",
        **kwargs,
    ) -> str:
        """音频 numpy(float32, 16kHz 单声道) → 文字;不可用/失败返回 ""(优雅降级)。"""
        if self.model is None:
            return ""
        if self._sherpa:
            try:
                stream = self.model.create_stream()
                stream.accept_waveform(sample_rate, audio_np)
                self.model.decode_stream(stream)
                return stream.result.text.strip()
            except Exception as exc:  # noqa: BLE001
                logger.debug("SenseVoice 转写失败: %s", exc)
                return ""
        # SenseVoice 语种:auto/zh/en/yue/ja/ko;非法值一律 auto(它自己判语种)。
        lang = language if language in ("auto", "zh", "en", "yue", "ja", "ko") else "auto"
        try:
            res = self.model.generate(
                input=audio_np,
                cache={},
                language=lang,
                use_itn=True,  # 逆文本正则化:数字/标点更规整
            )
            raw = res[0]["text"] if res else ""
            return self._clean(raw).strip()
        except Exception as exc:  # noqa: BLE001
            logger.debug("SenseVoice 转写失败: %s", exc)
            return ""

    @staticmethod
    def _clean(text: str) -> str:
        """去掉 SenseVoice 的富文本标记,返回纯正文。优先用官方后处理。"""
        if not text:
            return ""
        try:
            from funasr.utils.postprocess_utils import rich_transcription_postprocess

            return rich_transcription_postprocess(text)
        except Exception:  # noqa: BLE001 — 官方后处理不可用时退回正则清洗
            return _RICH_TAG.sub("", text)

    def __repr__(self) -> str:
        return f"SenseVoiceASR(model={self.model_name}, device={self._device})"
