"""聊过的话的检索索引:一个 SQLite 文件,FTS5 全文检索 + BM25 排序,落盘。

为什么是它,而不是「装了 chromadb 就用向量库」:

* **记得住**。原先的本地关键词索引只在内存里,重启一次就空 —— 而 ``.env.example`` 照抄出来的默认正是它。
* **轻**。向量库要 sentence-transformers → torch,第一句话要等模型载入,常驻多占近 1 GB,还要先下 470 MB;
  只调云端 API 的笔记本不该为记忆付这笔钱。SQLite 是标准库,毫秒级。
* **够用**。检索是模型自己在工具循环里做的(``memory__recall``,可以换词再查);重要的事另有笔记
  (``core/cognitive/long_term_memory.py``)整份在上下文里,不靠检索命中。

要向量语义:``KB_VECTOR_BACKEND=chroma``。原来 chroma 库里的内容第一次建库时读一遍带过来(直接读它的
sqlite 文件,不载 chromadb),原库不动。

分词用 ``core.cognitive.bm25_index.tokenize``(中文切单字 + 相邻双字),切好了再交给 FTS5,不依赖 SQLite 的中文支持。
不用 ``contentless_delete``:那要 SQLite 3.43,不少 Python 自带的更旧。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from core.cognitive.bm25_index import tokenize
from core.data_paths import data_path, data_path_or_legacy
from core.vector_backend import _FUNCTION_CHARS, SearchResult

logger = logging.getLogger("Galaxy.Memory.Sqlite")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(
    n INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, content TEXT NOT NULL, meta TEXT NOT NULL, ts REAL NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(w);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


#: 问句里的虚词,搜的时候不算数:「有什么用」不该翻出每一条带「什么」的话。
_ASKING = frozenset("什么 有什 么用 怎么 么样 怎样 为什 如何 多少 哪里 哪个 哪些 是不 不是 能不 吗的".split())


def _words(text: str) -> str:
    return " ".join(tokenize(text))


class SqliteRecallBackend:
    """与 ``core.vector_backend`` 的几个后端同一套接口。"""

    name = "sqlite"
    is_vector_mode = False

    def __init__(self, path: Optional[str] = None, *, chroma_import: bool = True) -> None:
        self.path = path or data_path("memory", "recall.db")
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._lock = threading.Lock()  # 记忆读写都在工作线程里,共用一条连接
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        if chroma_import:  # 旧 chroma 库里是聊过的话;知识库也用这个类,不该把它们收进去
            self._bring_over_chroma()

    # ── 写 ──────────────────────────────────────────────────────────

    def add_document(self, doc_id: str, content: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        self.add_documents([(doc_id, content, metadata or {}, time.time())])

    def add_documents(self, rows: Iterable[Tuple[str, str, Dict[str, Any], float]]) -> None:
        with self._lock, self._db:
            for doc_id, content, meta, ts in rows:
                old = self._db.execute("SELECT n FROM docs WHERE id=?", (doc_id,)).fetchone()
                if old:
                    self._db.execute("DELETE FROM words WHERE rowid=?", old)
                    self._db.execute("DELETE FROM docs WHERE n=?", old)
                cur = self._db.execute(
                    "INSERT INTO docs(id, content, meta, ts) VALUES(?,?,?,?)",
                    (doc_id, content, json.dumps(meta, ensure_ascii=False, default=str), ts),
                )
                self._db.execute("INSERT INTO words(rowid, w) VALUES(?,?)", (cur.lastrowid, _words(content)))

    def delete_document(self, doc_id: str) -> None:
        self.delete_documents([doc_id])

    def delete_documents(self, doc_ids: Iterable[str]) -> None:
        with self._lock, self._db:
            for doc_id in doc_ids:
                row = self._db.execute("SELECT n FROM docs WHERE id=?", (doc_id,)).fetchone()
                if row:
                    self._db.execute("DELETE FROM words WHERE rowid=?", row)
                    self._db.execute("DELETE FROM docs WHERE n=?", row)

    # ── 按 id 取 / 列 ─────────────────────────────────────────────────

    def get(self, doc_id: str) -> Optional[SearchResult]:
        with self._lock:
            row = self._db.execute("SELECT id, content, meta, ts FROM docs WHERE id=?", (doc_id,)).fetchone()
        return SearchResult(row[0], row[1], 1.0, {**json.loads(row[2]), "ts": row[3]}) if row else None

    def listing(self) -> List[Tuple[str, Dict[str, Any], float]]:
        """每条的 ``(id, metadata, 时间)``,按存进来的先后;不带正文。"""
        with self._lock:
            rows = self._db.execute("SELECT id, meta, ts FROM docs ORDER BY n").fetchall()
        return [(i, json.loads(m), ts) for i, m, ts in rows]

    def flag(self, key: str, value: Optional[str] = None) -> str:
        """库里的一个小标记:给了 ``value`` 就记下,返回现在的值(没有是空串)。"""
        with self._lock, self._db:
            if value is not None:
                self._db.execute("INSERT OR REPLACE INTO kv VALUES(?, ?)", (key, value))
            row = self._db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return str(row[0]) if row else ""

    # ── 查 ──────────────────────────────────────────────────────────

    def search(self, query: str, top_k: int = 5, *, by_single_char: bool = True) -> List[SearchResult]:
        """``by_single_char=False``:问的不止一个字时,双字词都没对上就算没有 —— 长资料里几乎什么单字都有。"""
        asked = set(tokenize(query)) - _FUNCTION_CHARS - _ASKING
        if not asked:
            return []
        # 先按双字词 / 英文词搜:单字太泛(「天」会翻出每一句带「今天」的话)。一条都没有时才退到单字
        long_words = {w for w in asked if len(w) > 1}
        singles = asked - long_words if by_single_char or not long_words else set()
        for words in filter(None, (long_words, singles)):
            found = self._match(words, top_k)
            if found:
                return found
        return []

    def _match(self, words: Set[str], top_k: int) -> List[SearchResult]:
        match = " OR ".join(f'"{w}"' for w in sorted(words))
        with self._lock:
            rows = self._db.execute(
                "SELECT d.id, d.content, d.meta, d.ts FROM words JOIN docs d ON d.n = words.rowid "
                "WHERE words MATCH ? ORDER BY bm25(words), d.ts DESC LIMIT ?",
                (match, int(top_k)),
            ).fetchall()
        out = []
        for doc_id, content, meta, ts in rows:
            # 分数 = 问到的词命中了几成(0~1,与别的后端同一个量纲);BM25 只管排序
            score = len(words & set(tokenize(content))) / len(words)
            out.append(
                SearchResult(doc_id=doc_id, content=content, score=score, metadata={**json.loads(meta), "ts": ts})
            )
        return out

    @property
    def document_count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT count(*) FROM docs").fetchone()[0])

    # ── 旧库带过来(只做一次)─────────────────────────────────────────

    def _bring_over_chroma(self) -> None:
        if self.flag("chroma_imported"):
            return
        base = os.environ.get("CHROMA_PERSIST_DIR", "").strip() or data_path_or_legacy("chroma_db", "./chroma_db")
        src = os.path.join(base, "chroma.sqlite3")
        rows: List[Tuple[str, str, Dict[str, Any], float]] = []
        if os.path.exists(src):
            try:
                rows = _read_chroma(src)
                self.add_documents(rows)
                logger.info("从旧的 chroma 记忆库带过来 %d 条(原库没动): %s", len(rows), src)
            except (sqlite3.Error, ValueError, OSError) as exc:  # 下次开机再试,不标完成
                logger.warning("旧的 chroma 记忆库读不出来,这次没带过来: %s", exc)
                return
        self.flag("chroma_imported", str(len(rows)))


def _read_chroma(src: str) -> List[Tuple[str, str, Dict[str, Any], float]]:
    """直接读 chroma 自己的 sqlite:每条的正文在 ``chroma:document`` 那一格,其余格是 metadata。"""
    collection = os.environ.get("KB_COLLECTION", "galaxy_knowledge")
    db = sqlite3.connect(f"file:{os.path.abspath(src)}?mode=ro", uri=True)
    try:
        cells = db.execute(
            "SELECT e.id, e.embedding_id, strftime('%s', e.created_at), m.key, "
            "coalesce(m.string_value, m.int_value, m.float_value, m.bool_value) "
            "FROM embeddings e JOIN embedding_metadata m ON m.id = e.id "
            "JOIN segments s ON s.id = e.segment_id JOIN collections c ON c.id = s.collection WHERE c.name = ?",
            (collection,),
        ).fetchall()
    finally:
        db.close()
    docs: Dict[int, Dict[str, Any]] = {}
    for n, eid, ts, key, value in cells:
        doc = docs.setdefault(n, {"id": eid, "ts": float(ts or 0.0), "text": "", "meta": {}})
        if key == "chroma:document":
            doc["text"] = value or ""
        elif key == "_doc_id":
            doc["id"] = value or eid
        else:
            doc["meta"][key] = value
    return [(d["id"], d["text"], d["meta"], d["ts"]) for d in docs.values() if d["text"]]


__all__ = ["SqliteRecallBackend"]
