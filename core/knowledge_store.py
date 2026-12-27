"""知识库的存放处:你存进来的资料、论文、项目,都在 ``<数据目录>/unified_kb/knowledge.db`` 一个文件里。

检索用聊天记忆同一套全文索引(``core/memory/sqlite_backend.py``:落盘、中文切词、BM25),不载模型;
``KB_VECTOR_BACKEND=chroma`` 时另加一路向量语义,两路的结果穿插着给。

一份长资料切成小段存,每段记着自己是谁的第几段;段接段就是原文,一个字不少。

* 同一份内容再存一次:不重复存。
* 同一个来源内容变了(文件改过、网页更新):旧的那份换掉。

对外的门面是 ``core/rag_memory.py``;节点 Node_105 是它的 HTTP 面(共用一份 ``kb``)。
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

from core.data_paths import brought_over
from core.memory.sqlite_backend import SqliteRecallBackend

logger = logging.getLogger("Galaxy.KnowledgeStore")

#: 一段多长:检索到就能整段给模型看,又不至于一段里讲好几件事。
CHUNK_CHARS = 800
_SENTENCE_ENDS = ("\n", "。", "!", "?", ";", ". ", "! ", "? ")


@dataclass
class KnowledgeEntry:
    """一条知识:一小段资料,或直接记进来的一条。"""

    id: str
    content: str
    source_type: str  # file / url / text / academic / github / memos …
    source: str
    metadata: Dict[str, Any]
    embedding: Optional[List[float]] = None
    timestamp: float = 0.0


def split_text(text: str, size: int = CHUNK_CHARS) -> List[str]:
    """切成不超过 ``size`` 的小段,尽量断在段落或句子末尾。拼起来就是原文。"""
    parts, start = [], 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            cut = max(text.rfind(m, start + size // 2, end) + len(m) for m in _SENTENCE_ENDS)
            end = cut if cut > start + size // 2 else end
        parts.append(text[start:end])
        start = end
    return parts


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:20]


class _Entries(Mapping):
    """全部条目,按 id 取。直接看库,不在内存里另留一份(别的进程存进来的也看得见)。"""

    def __init__(self, index: SqliteRecallBackend) -> None:
        self._index = index

    def __getitem__(self, entry_id: str) -> KnowledgeEntry:
        row = self._index.get(entry_id)
        if row is None:
            raise KeyError(entry_id)
        return _entry(row.doc_id, row.content, row.metadata)

    def __iter__(self) -> Iterator[str]:
        return iter([row[0] for row in self._index.listing()])

    def __len__(self) -> int:
        return self._index.document_count


def _entry(entry_id: str, content: str, stored: Dict[str, Any]) -> KnowledgeEntry:
    meta = dict(stored)
    ts = float(meta.pop("ts", 0.0) or 0.0)
    return KnowledgeEntry(entry_id, content, meta.pop("_type", ""), meta.pop("_source", ""), meta, timestamp=ts)


class KnowledgeStore:
    def __init__(self, persist_dir: Optional[str] = None) -> None:
        self.persist_dir = persist_dir or brought_over("unified_kb", "./unified_kb")
        self._index = SqliteRecallBackend(os.path.join(self.persist_dir, "knowledge.db"), chroma_import=False)
        self._vectors = self._vector_backend()
        self.knowledge_entries = _Entries(self._index)
        self._bring_over_json()

    def _vector_backend(self):
        """明说要向量库、而且真起来了才有;否则就是全文检索一路。"""
        if os.getenv("KB_VECTOR_BACKEND", "").strip().lower() not in ("chroma", "qdrant"):
            return None
        from core.vector_backend import create_vector_backend

        backend = create_vector_backend(chroma_persist_dir=os.path.join(self.persist_dir, "chroma_db"))
        return backend if backend.is_vector_mode else None

    # ── 存 ──────────────────────────────────────────────────────────

    def _put(self, entries: Sequence[KnowledgeEntry]) -> None:
        self._index.add_documents(
            (e.id, e.content, {**e.metadata, "_source": e.source, "_type": e.source_type}, e.timestamp) for e in entries
        )
        for e in entries if self._vectors is not None else ():
            self._vectors.add_document(e.id, e.content, e.metadata)

    def ingest_knowledge(
        self,
        content: str,
        source: str = "direct",
        source_type: str = "text",
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        timestamp: float = 0.0,
    ) -> str:
        """记一条短的(论文摘要、修复经验……),整条不切。同一来源的同一段话只有一条。返回条目 id。"""
        meta = {**(metadata or {}), **({"tags": tags} if tags else {})}
        entry_id = _digest(f"{source}\n{content}")
        self._put([KnowledgeEntry(entry_id, content, source_type, source, meta, timestamp=timestamp or time.time())])
        return entry_id

    def add_document(
        self,
        text: str,
        source: str,
        source_type: str = "text",
        *,
        title: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        timestamp: float = 0.0,
    ) -> Dict[str, Any]:
        """存一整份资料。返回 ``{"id", "title", "parts", "status"}``;``status``:new / same(已经有了)/ updated。"""
        doc = _digest(text)
        there = self._index.get(f"{doc}-1")
        if there is not None:
            meta = there.metadata
            return {"id": doc, "title": meta.get("title", ""), "parts": meta.get("parts", 1), "status": "same"}
        older = []
        if source_type != "text":  # 直接给的一段话没有「地址」,两段不同的话不是新旧关系
            # 旧版把一篇论文按「来源#1、来源#2……」分开存,重新存这一篇时一起换掉
            older = [
                i
                for i, m, _ts in self._index.listing()
                if m.get("doc") and re.sub(r"(?<=\w)#\d+$", "", m.get("_source") or "") == source
            ]
        parts = split_text(text)
        base = {**(metadata or {}), "title": title or os.path.basename(source) or source, "doc": doc}
        now = timestamp or time.time()
        self._put(
            [
                KnowledgeEntry(
                    f"{doc}-{n}", part, source_type, source, {**base, "part": n, "parts": len(parts)}, timestamp=now
                )
                for n, part in enumerate(parts, 1)
            ]
        )
        self._delete(older)
        return {"id": doc, "title": base["title"], "parts": len(parts), "status": "updated" if older else "new"}

    def add_file(self, path: str, metadata: Optional[Dict[str, Any]] = None, title: str = "") -> Dict[str, Any]:
        """存一个文件(PDF / Word / PPT / 网页 / 文本)。读不出文字时抛 ``Unreadable``。"""
        from core.document_text import read_document

        with open(path, "rb") as fh:
            found, text = read_document(fh.read(), path)
        return self.add_document(
            text, os.path.abspath(path), "file", title=title or found or os.path.basename(path), metadata=metadata
        )

    # ── 查 ──────────────────────────────────────────────────────────

    def search_keyword(self, query: str, top_k: int = 5) -> List[KnowledgeEntry]:
        return [_entry(r.doc_id, r.content, r.metadata) for r in self._index.search(query, top_k, by_single_char=False)]

    def search_vector(self, query: str, top_k: int = 5) -> List[KnowledgeEntry]:
        if self._vectors is None:
            return self.search_keyword(query, top_k)
        found = (self.knowledge_entries.get(r.doc_id) for r in self._vectors.search(query, top_k))
        return [e for e in found if e is not None]

    def search_hybrid(
        self, query: str, top_k: int = 5, source_types: Optional[Iterable[str]] = None
    ) -> List[KnowledgeEntry]:
        """两路(全文 + 向量,后者开了才有)穿插去重。``source_types`` 只要这几类。"""
        wanted = set(source_types or ())
        n = top_k * 10 if wanted else top_k
        lanes = [self.search_keyword(query, n)]
        if self._vectors is not None:
            lanes.append(self.search_vector(query, n))
        out: Dict[str, KnowledgeEntry] = {}
        for entry in itertools.chain.from_iterable(itertools.zip_longest(*lanes)):
            if entry is not None and (not wanted or entry.source_type in wanted):
                out.setdefault(entry.id, entry)
        return list(out.values())[:top_k]

    def whole(self, doc: str) -> Optional[KnowledgeEntry]:
        """一整份资料的原文(各段接起来)。没有返回 None。"""
        first = self.knowledge_entries.get(f"{doc}-1")
        if first is None:
            return None
        rest = (self.knowledge_entries.get(f"{doc}-{n}") for n in range(2, int(first.metadata.get("parts", 1)) + 1))
        first.id, first.content = doc, first.content + "".join(e.content for e in rest if e is not None)
        return first

    def documents(self) -> List[Dict[str, Any]]:
        """存着哪些资料,新的在前。"""
        docs: Dict[str, Dict[str, Any]] = {}
        for entry_id, meta, ts in self._index.listing():
            key = meta.get("doc") or entry_id
            if key not in docs:
                kind, source = meta.get("_type", ""), meta.get("_source", "")
                title = meta.get("title") or source
                docs[key] = {"id": key, "title": title, "kind": kind, "source": source, "parts": 0, "ts": ts}
            docs[key]["parts"] += 1
        return sorted(docs.values(), key=lambda d: -d["ts"])

    # ── 删 ──────────────────────────────────────────────────────────

    def _delete(self, entry_ids: Sequence[str]) -> None:
        self._index.delete_documents(entry_ids)
        for entry_id in entry_ids if self._vectors is not None else ():
            self._vectors.delete_document(entry_id)

    def remove(self, key: str) -> List[str]:
        """按 id / 标题 / 来源删。返回删掉的资料名。"""
        gone: Dict[str, str] = {}
        for entry_id, meta, _ts in self._index.listing():
            if key and key in (entry_id, meta.get("doc"), meta.get("title"), meta.get("_source")):
                gone[entry_id] = meta.get("title") or meta.get("_source") or entry_id
        self._delete(list(gone))
        return list(dict.fromkeys(gone.values()))

    def clear(self) -> None:
        self._delete(list(self.knowledge_entries))

    # ── 旧格式带过来(只做一次)───────────────────────────────────────

    def _bring_over_json(self) -> None:
        """原来整库是一个 ``knowledge.json``,同一篇存几次就有几份;收进来时顺手去重。原文件不动。"""
        path = os.path.join(self.persist_dir, "knowledge.json")
        if not os.path.exists(path) or self._index.flag("json_imported"):
            return
        try:
            with open(path, encoding="utf-8") as fh:
                rows = [KnowledgeEntry(**row) for row in json.load(fh)]
        except (OSError, ValueError, TypeError) as exc:  # 下次开机再试
            logger.warning("旧的知识库文件读不出来,这次没带过来: %s", exc)
            return
        for e in rows:
            text = e.content
            if e.source_type == "url" and "<html" in text[:1000].lower():  # 以前存的是网页源码
                from core.document_text import html_to_text

                text = html_to_text(text) or text
            if len(text) > 2 * CHUNK_CHARS:
                title = str(e.metadata.get("title") or "")
                self.add_document(
                    text, e.source, e.source_type, title=title, metadata=e.metadata, timestamp=e.timestamp
                )
            elif text.strip():
                self.ingest_knowledge(text, e.source, e.source_type, metadata=e.metadata, timestamp=e.timestamp)
        self._index.flag("json_imported", str(len(rows)))
        logger.info("旧知识库带过来 %d 条(原文件没动): %s", len(rows), path)
