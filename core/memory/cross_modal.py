"""图片记忆(CLIP)和声音记忆(CLAP)共用的那一半:媒体编成向量存进 Chroma,用一句话找回来。

两边各自只管「这句话 / 这份媒体怎么编成向量」,见 ``clip_provider.py`` / ``clap_provider.py``。
文字说明由 vector 后端另存一份,所以这里没装库、没下到权重时,按当时说的话仍然找得到那张图。
"""

from __future__ import annotations

import importlib.util
import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from core.data_paths import data_path
from core.memory.base import MemoryHit, MemoryProvider

logger = logging.getLogger("Galaxy.Memory.CrossModal")

#: 权重没下下来,隔多久再试。不隔的话每说一句话都要重新等一遍下载超时。
RETRY_AFTER_S = 600.0


class CrossModalProvider(MemoryProvider):
    modality = ""
    dir_env: Tuple[str, ...] = ()
    needs: Tuple[str, ...] = ()
    #: 低于这个相似度的不算找到;与最像的那份差出 ``near`` 的也不要。
    min_score = 0.0
    near = 2.0

    def __init__(self) -> None:
        self._model: Any = None
        self._col: Any = None
        self._failed_at = 0.0
        self._lock = threading.Lock()

    def _load(self) -> Any:
        raise NotImplementedError

    def _embed_text(self, text: str) -> List[float]:
        raise NotImplementedError

    def _embed_media(self, path: str) -> List[float]:
        raise NotImplementedError

    def available(self) -> bool:
        missing = [m for m in self.needs if importlib.util.find_spec(m) is None]
        if missing:
            logger.info("%s 记忆没开:缺 %s", self.backend_name, "、".join(missing))
        return not missing

    def _get_model(self) -> Any:
        with self._lock:
            if self._model is None:
                if self._failed_at and time.monotonic() - self._failed_at < RETRY_AFTER_S:
                    raise RuntimeError("权重刚才没下下来,过一会儿再试")
                from core.memory._hf_mirror import ensure_hf_mirror

                ensure_hf_mirror()  # 要赶在 huggingface_hub 被 import 之前
                try:
                    self._model = self._load()
                except Exception as exc:
                    self._failed_at = time.monotonic()
                    logger.warning(
                        "%s 的模型没加载成,%s这部分暂时不能按内容找: %s", self.backend_name, self.modality, exc
                    )
                    raise
        return self._model

    def _get_col(self) -> Any:
        with self._lock:
            if self._col is None:
                import chromadb

                persist = next((v for v in map(os.getenv, self.dir_env) if v), "")
                persist = persist or data_path(f"{self.backend_name}_memory")
                os.makedirs(persist, exist_ok=True)
                self._col = chromadb.PersistentClient(path=persist).get_or_create_collection(
                    f"galaxy_{self.backend_name}_memory", metadata={"hnsw:space": "cosine"}
                )
        return self._col

    def remember(
        self,
        content: str,
        *,
        modality: str = "text",
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        md = metadata or {}
        path = md.get("media_path") or ""
        if modality != self.modality or not os.path.exists(path):
            return
        try:
            kept = {k: v for k, v in md.items() if k != "media_path" and isinstance(v, (str, int, float, bool))}
            kept["modality"] = modality
            if tags:
                kept["tags"] = ",".join(tags)
            # 同一张图(字节相同)只记第一次,配的也是当时那句话:界面没变时,之后每说一句截到的都是它
            doc_id = str(md.get("id") or md.get("media_id") or uuid.uuid4().hex)
            if self._get_col().get(ids=[doc_id], include=[])["ids"]:
                return
            self._get_col().add(
                ids=[doc_id],
                embeddings=[self._embed_media(path)],
                documents=[content or f"[{modality}]"],
                metadatas=[kept],
            )
        except Exception as exc:  # noqa: BLE001 — 写入失败不影响主流程
            logger.warning("%s 没记住这份媒体: %s", self.backend_name, exc)

    def recall(self, query: str, *, top_k: int = 5) -> List[MemoryHit]:
        if not query.isascii():  # 这两个模型的文字那一半只懂英文;中文问法由 memory__recall 的 also 给出英文
            return []
        try:
            col = self._get_col()
            count = col.count()
            if not count:
                return []
            found = col.query(query_embeddings=[self._embed_text(query)], n_results=min(top_k, count))
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s recall failed: %s", self.backend_name, exc)
            return []
        hits = [
            MemoryHit(str(doc), round(1.0 - float(dist), 4), self.backend_name, self.modality, dict(meta or {}))
            for doc, dist, meta in zip(found["documents"][0], found["distances"][0], found["metadatas"][0])
        ]
        floor = max(self.min_score, hits[0].score - self.near) if hits else 0.0
        return [h for h in hits if h.score >= floor]
