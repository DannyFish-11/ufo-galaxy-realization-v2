"""声音记忆:CLAP 把声音和文字编进同一个向量空间,一句话就能找回相关的录音(不靠转写出来的字)。

模型 ``laion/clap-htsat-unfused``,经 ``transformers`` 加载,首次用时下载权重。
"""

from __future__ import annotations

import os
from typing import Any, List

from core.memory.cross_modal import CrossModalProvider

_SR = 48000  # CLAP 只收这个采样率


class ClapMemoryProvider(CrossModalProvider):
    backend_name = "clap"
    modality = "audio"
    dir_env = ("GALAXY_CLAP_DIR",)
    needs = ("chromadb", "transformers", "torch", "librosa")

    def _load(self) -> Any:
        from transformers import ClapModel, ClapProcessor

        name = os.getenv("GALAXY_CLAP_MODEL") or "laion/clap-htsat-unfused"
        return ClapModel.from_pretrained(name).eval(), ClapProcessor.from_pretrained(name)

    def _vector(self, method: str, **inputs: Any) -> List[float]:
        import torch

        model, processor = self._get_model()
        with torch.no_grad():
            out = getattr(model, method)(**processor(return_tensors="pt", **inputs))
        out = getattr(out, "pooler_output", out)  # transformers 5 起外面包了一层,之前直接就是张量
        return (out / out.norm(dim=-1, keepdim=True))[0].tolist()

    def _embed_text(self, text: str) -> List[float]:
        return self._vector("get_text_features", text=[text], padding=True)

    def _embed_media(self, path: str) -> List[float]:
        import inspect

        import librosa

        wave, _ = librosa.load(path, sr=_SR, mono=True)
        # transformers 5 把参数名从 audios 改成了 audio;旧名传进去会被悄悄扔掉
        takes = inspect.signature(type(self._get_model()[1]).__call__).parameters
        return self._vector(
            "get_audio_features", **{"audio" if "audio" in takes else "audios": wave}, sampling_rate=_SR
        )
