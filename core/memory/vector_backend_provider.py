"""聊过的话:写进检索索引、按需查回来。

默认是落盘的全文索引(``core/memory/sqlite_backend.py``);``KB_VECTOR_BACKEND=chroma|qdrant`` 时用向量库。
非文本模态在这里只存它的文字说明,真正跨模态走 OmniSimpleMemProvider。
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import Any, Dict, List, Optional

from core.memory.base import MemoryHit, MemoryProvider

logger = logging.getLogger("Galaxy.Memory.Vector")


class VectorBackendProvider(MemoryProvider):
    backend_name = "vector_backend"

    def __init__(self) -> None:
        self._backend = None

    def _get(self):
        if self._backend is None:
            pref = os.getenv("KB_VECTOR_BACKEND", "auto").strip().lower()
            if pref in ("chroma", "qdrant"):  # 明说要向量库的,照办
                from core.vector_backend import create_vector_backend

                self._backend = create_vector_backend(backend=pref)
            if self._backend is None or type(self._backend).__name__ == "_LocalKeywordBackend":
                # auto / local,或向量库起不来:落盘的全文索引。不退到只在内存里的那个 —— 重启就忘光
                from core.memory.sqlite_backend import SqliteRecallBackend

                self._backend = SqliteRecallBackend()
        return self._backend

    def available(self) -> bool:
        try:
            return self._get() is not None
        except Exception as exc:  # noqa: BLE001
            logger.debug("vector backend unavailable: %s", exc)
            return False

    def remember(
        self,
        content: str,
        *,
        modality: str = "text",
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not content:
            return
        try:
            md: Dict[str, Any] = dict(metadata or {})
            if tags:
                md["tags"] = tags
            md.setdefault("modality", modality)
            doc_id = str(md.get("id") or f"mem_{uuid.uuid4().hex[:12]}")
            self._get().add_document(doc_id, content, md)
        except Exception as exc:  # noqa: BLE001 — 记忆写入失败不影响主流程
            logger.debug("vector remember failed: %s", exc)

    def recall(self, query: str, *, top_k: int = 5) -> List[MemoryHit]:
        if not query:
            return []
        try:
            results = self._get().search(query, top_k=top_k)
        except Exception as exc:  # noqa: BLE001
            logger.debug("vector recall failed: %s", exc)
            return []
        hits: List[MemoryHit] = []
        for r in results or []:
            hits.append(
                MemoryHit(
                    content=getattr(r, "content", "") or "",
                    score=float(getattr(r, "score", 0.0) or 0.0),
                    source=self.backend_name,
                    modality=str((getattr(r, "metadata", {}) or {}).get("modality", "text")),
                    metadata=getattr(r, "metadata", {}) or {},
                )
            )
        return hits
