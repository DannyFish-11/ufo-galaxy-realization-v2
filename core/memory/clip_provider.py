"""图片记忆:CLIP 把图和文字编进同一个向量空间,一句话就能找回相关的画面(不靠图上配的文字说明)。

模型 ``clip-ViT-B-32``,经 ``sentence-transformers`` 加载,首次用时下载约 600 MB。视频按关键帧存,每帧就是一张图。
"""

from __future__ import annotations

import os
from typing import Any, List

from core.memory.cross_modal import CrossModalProvider

_DEFAULT = "clip-ViT-B-32"


class ClipMemoryProvider(CrossModalProvider):
    backend_name = "clip"
    modality = "image"
    dir_env = ("GALAXY_CLIP_DIR", "CHROMA_PERSIST_DIR")
    needs = ("chromadb", "sentence_transformers", "PIL")

    def __init__(self) -> None:
        super().__init__()
        self._name = os.getenv("GALAXY_CLIP_MODEL") or _DEFAULT
        if os.path.basename(self._name) == _DEFAULT:
            # 真权重实测(8 张不同的图):问对了的 0.26–0.31,不相干的都在 0.23 以下。别的型号分数尺度不同,不设线
            self.min_score, self.near = 0.24, 0.04

    def _load(self) -> Any:
        from sentence_transformers import SentenceTransformer

        return SentenceTransformer(self._name)

    def _embed_text(self, text: str) -> List[float]:
        return self._get_model().encode(text, normalize_embeddings=True).tolist()

    def _embed_media(self, path: str) -> List[float]:
        from PIL import Image

        with Image.open(path) as im:
            return self._get_model().encode(im.convert("RGB"), normalize_embeddings=True).tolist()
