"""
core.cognitive.long_term_memory — Cross-session Long-term Memory
================================================================

Provides :class:`LongTermMemory`: a persistent, cross-session memory store for
accumulated preferences, factual knowledge, and historical interaction patterns.

Design
------
- **Traceable** — every write records a ``trace_id``, ``session_id``, and
  ``timestamp`` so the origin of each piece of knowledge can be audited.
- **Namespaced** — keys are prefixed with a ``namespace`` (default
  ``"global"``) to prevent collision between different concern domains
  (e.g. ``"preferences"``, ``"facts"``, ``"skills"``).
- **On disk, in a file people can read** — the process-wide instance keeps its
  entries in ``$GALAXY_DATA_DIR/memory/MEMORY.md``: one ``- key: value`` line per
  note, grouped by namespace.  Edit it in any editor; the change is picked up on
  the next read.  Written by the model through ``memory__save`` /
  ``memory__forget`` (``core/memory/tools.py``) and put whole into the system
  prompt (:meth:`LongTermMemory.as_prompt`).  Instances built without ``path``
  stay in memory.
- **Distinct from working memory** — short-lived per-task context lives in
  :class:`~core.cognitive.working_memory.WorkingMemory`; only information
  worth retaining across sessions belongs here.

Configuration (``config.json``)
--------------------------------
- ``enable_cognitive_memory_split`` (bool, default ``true``) — master switch.
- ``long_term_memory_max_entries``  (int, default ``500``) — max total entries
  before oldest-by-timestamp eviction.

Usage::

    from core.cognitive.long_term_memory import get_long_term_memory

    ltm = get_long_term_memory()
    ltm.store(key="user_language", value="zh-CN", namespace="preferences",
              trace_id="trace_abc", session_id="sess_xyz")
    val = ltm.retrieve(key="user_language", namespace="preferences")
    history = ltm.retrieve_all(namespace="preferences")
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("Galaxy.Cognitive.LongTermMemory")

#: 整份笔记放进系统提示时最多多少字。再多就挤掉对话本身 —— 超了只留最近更新的,并告诉模型该收拾了。
PROMPT_CHARS = 6000

_TITLES = {"preferences": "喜好与习惯", "facts": "事实与决定"}
_HEADER = "# 记忆\n\n智能体记着的事,各个窗口共用。可以直接改:一行一条 `- 名字: 内容`,下一句话就生效。\n"
_WHEN = re.compile(r" *<!--[^>]*-->$")
_LINE = re.compile(r"^- (?P<key>.+?)[::] ?(?P<value>.*?)(?: *<!-- (?P<when>[^>]*?) -->)?$")


class LongTermMemoryEntry:
    """Single entry in long-term memory.

    Attributes
    ----------
    key:        Entry key within its namespace.
    value:      Stored value (any JSON-serialisable type).
    namespace:  Logical grouping (``"preferences"``, ``"facts"``, etc.).
    trace_id:   Correlation ID of the write request.
    session_id: Session that produced this entry.
    timestamp:  Unix epoch seconds of the write.
    """

    __slots__ = ("key", "value", "namespace", "trace_id", "session_id", "timestamp")

    def __init__(
        self,
        key: str,
        value: Any,
        namespace: str,
        trace_id: str = "",
        session_id: str = "",
    ) -> None:
        self.key = key
        self.value = value
        self.namespace = namespace
        self.trace_id = trace_id
        self.session_id = session_id
        self.timestamp = time.time()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "namespace": self.namespace,
            "trace_id": self.trace_id,
            "session_id": self.session_id,
            "timestamp": self.timestamp,
        }


class LongTermMemory:
    """Cross-session long-term memory store.

    Parameters
    ----------
    max_entries:
        Maximum total entries across all namespaces before oldest-entry eviction.
    enabled:
        When *False* the store is a no-op; callers fall back to other sources.
    """

    def __init__(
        self,
        max_entries: Optional[int] = None,
        enabled: Optional[bool] = None,
        path: Optional[str] = None,
    ) -> None:
        cfg = self._read_config()
        self._max_entries = (
            max_entries if max_entries is not None else int(cfg.get("long_term_memory_max_entries", 500))
        )
        self._enabled = enabled if enabled is not None else bool(cfg.get("enable_cognitive_memory_split", True))
        # namespace → {key → LongTermMemoryEntry}
        self._store: Dict[str, Dict[str, LongTermMemoryEntry]] = {}
        # Flat list for eviction ordering
        self._insertion_order: List[tuple] = []  # (timestamp, namespace, key)
        self._lock = threading.RLock()
        self._path = path
        self._unreadable = False
        self._seen: Optional[tuple] = None  # 上次读 / 写完时文件的 (mtime_ns, size);人改过就不一样
        logger.debug(
            "LongTermMemory init | max_entries=%d enabled=%s",
            self._max_entries,
            self._enabled,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def store(
        self,
        *,
        key: str,
        value: Any,
        namespace: str = "global",
        trace_id: str = "",
        session_id: str = "",
    ) -> bool:
        """Store or overwrite a key in the given namespace.

        Parameters
        ----------
        key:        Entry key.
        value:      Value to store.  Must be JSON-serialisable.
        namespace:  Logical partition (default ``"global"``).
        trace_id:   Correlation ID for traceability.
        session_id: Session that produced this entry.

        Returns *False* when nothing was stored (disabled, or the file could not be written).
        """
        if not self._enabled:
            return False
        if self._path:  # 一条就是文件里的一行
            key, value = _one_line(key).replace(":", "：").strip(), _one_line(value)
        entry = LongTermMemoryEntry(
            key=key,
            value=value,
            namespace=namespace,
            trace_id=trace_id,
            session_id=session_id,
        )
        with self._lock:
            self._refresh()
            if namespace not in self._store:
                self._store[namespace] = {}
            # 修复:覆盖写时必须先移除旧的插入序元组,否则 ① 淘汰会弹出旧元组、
            # 误删【刚刷新】的同名条目(热键越新越先被杀);② _insertion_order
            # 在覆盖密集的负载下无界增长。
            if key in self._store[namespace]:
                self._insertion_order = [t for t in self._insertion_order if not (t[1] == namespace and t[2] == key)]
            self._store[namespace][key] = entry
            self._insertion_order.append((entry.timestamp, namespace, key))
            self._evict_if_needed()
            saved = self._write()
        logger.debug("LongTermMemory.store ns=%s key=%s trace=%s", namespace, key, trace_id)
        return saved

    def retrieve(self, *, key: str, namespace: str = "global", default: Any = None) -> Any:
        """Retrieve the value stored under *key* in *namespace*.

        Returns *default* when disabled or key not found.
        """
        if not self._enabled:
            return default
        with self._lock:
            self._refresh()
            entry = self._store.get(namespace, {}).get(key)
        if entry is None:
            return default
        return entry.value

    def retrieve_entry(self, *, key: str, namespace: str = "global") -> Optional[Dict[str, Any]]:
        """Retrieve the full :class:`LongTermMemoryEntry` dict or *None*."""
        if not self._enabled:
            return None
        with self._lock:
            self._refresh()
            entry = self._store.get(namespace, {}).get(key)
        if entry is None:
            return None
        return entry.to_dict()

    def retrieve_all(self, *, namespace: str = "global") -> List[Dict[str, Any]]:
        """Return all entries in *namespace* sorted by timestamp (oldest first)."""
        if not self._enabled:
            return []
        with self._lock:
            self._refresh()
            ns_store = self._store.get(namespace, {})
            entries = sorted(ns_store.values(), key=lambda e: e.timestamp)
        return [e.to_dict() for e in entries]

    def search(self, *, query: str, namespace: str = "global", top_k: int = 5) -> List[Dict[str, Any]]:
        """按相关度检索条目（零依赖 BM25 词法检索，无需 embedding 服务）。

        在 ``key + value`` 文本上做 BM25 排序，返回最相关的若干条目（每条附 ``_score``）。
        BM25 不可用时优雅返回空表，绝不影响调用方。
        """
        if not self._enabled or not query:
            return []
        with self._lock:
            self._refresh()
            entries = list(self._store.get(namespace, {}).values())
        if not entries:
            return []
        try:
            from core.cognitive.bm25_index import bm25_rank

            docs = [(str(i), f"{e.key} {e.value}") for i, e in enumerate(entries)]
            ranked = bm25_rank(query, docs, top_k=top_k)
            out: List[Dict[str, Any]] = []
            for idx_str, score in ranked:
                d = entries[int(idx_str)].to_dict()
                d["_score"] = round(score, 4)
                out.append(d)
            return out
        except Exception as exc:  # noqa: BLE001
            logger.debug("LongTermMemory.search BM25 不可用: %s", exc)
            return []

    def forget(self, *, key: str, namespace: str = "global") -> bool:
        """Remove a single entry. Returns *True* if the key was present."""
        with self._lock:
            self._refresh()
            ns = self._store.get(namespace, {})
            if key in ns:
                del ns[key]
                # 同步清插入序,避免陈腐元组挤占淘汰配额/误伤未来同名新条目
                self._insertion_order = [t for t in self._insertion_order if not (t[1] == namespace and t[2] == key)]
                return self._write()
        return False

    def forget_namespace(self, *, namespace: str) -> int:
        """Remove all entries in *namespace*. Returns the number removed."""
        with self._lock:
            self._refresh()
            ns = self._store.pop(namespace, {})
            self._insertion_order = [t for t in self._insertion_order if t[1] != namespace]
            self._write()
        return len(ns)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def stats(self) -> Dict[str, Any]:
        """Return observable statistics."""
        with self._lock:
            self._refresh()
            total = sum(len(ns) for ns in self._store.values())
            namespaces = list(self._store.keys())
        return {
            "total_entries": total,
            "max_entries": self._max_entries,
            "namespaces": namespaces,
            "enabled": self._enabled,
        }

    def keys(self) -> List[str]:
        with self._lock:
            self._refresh()
            return [key for ns in self._store.values() for key in ns]

    def as_prompt(self) -> str:
        """整份笔记,给系统提示用;一条都没有是空串。笔记没变,字就逐个不变(前缀缓存靠它)。"""
        return self._render_prompt()[0]

    def prompt_is_full(self) -> bool:
        """有没有因为放不下而没进提示的笔记。"""
        return self._render_prompt()[1] > 0

    def _render_prompt(self) -> tuple:
        if not self._enabled:
            return "", 0
        with self._lock:
            self._refresh()
            entries = sorted((e for ns in self._store.values() for e in ns.values()), key=lambda e: -e.timestamp)
            room, kept = PROMPT_CHARS, set()
            for e in entries:  # 新的先占位置
                room -= len(e.key) + len(str(e.value)) + 4
                if room < 0:
                    break
                kept.add((e.namespace, e.key))
            blocks = []
            for ns, items in self._store.items():
                lines = [f"- {_say(e)}" for e in items.values() if (ns, e.key) in kept]
                if lines:
                    blocks.append(f"{_TITLES.get(ns, ns)}:\n" + "\n".join(lines))
        return "\n".join(blocks), len(entries) - len(kept)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _stat(self) -> Optional[tuple]:
        try:
            st = os.stat(self._path or "")
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def _refresh(self) -> None:
        """文件比手里的新(人改过、或刚启动)就重读。调用方持锁。"""
        if not self._path:
            return
        now = self._stat()
        if now == self._seen:
            return
        if now is None:  # 人把文件删了,就是都不要了
            self._store, self._insertion_order, self._seen = {}, [], None
            return
        try:
            with open(self._path, encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            self._unreadable = True  # 绝不能拿手里这份盖掉它:里面是人写的字
            logger.warning("笔记文件读不出来(请存成 UTF-8),先用内存里的、也不写回: %s", exc)
            return
        self._unreadable = False
        self._store, self._insertion_order, self._seen = {}, [], now
        namespace = "facts"
        for raw in text.splitlines():
            line = raw.strip()
            if line.startswith("## "):
                name = line[3:].strip()
                namespace = next((ns for ns, title in _TITLES.items() if title == name), name)
                continue
            m = _LINE.match(line)
            if m and m["value"].strip():
                entry = LongTermMemoryEntry(key=m["key"].strip(), value=m["value"].strip(), namespace=namespace)
                entry.timestamp = _parse_when(m["when"]) or now[0] / 1e9
            elif line and not line.startswith("# ") and line not in _HEADER:  # 人随手写的一句,没按格式:也留着
                entry = LongTermMemoryEntry(key=_WHEN.sub("", line).lstrip("- ").strip(), value="", namespace=namespace)
                entry.timestamp = now[0] / 1e9
            else:
                continue
            self._store.setdefault(namespace, {})[entry.key] = entry
        self._insertion_order = sorted((e.timestamp, ns, e.key) for ns, d in self._store.items() for e in d.values())

    def _write(self) -> bool:
        """整份写回。调用方持锁。没有 ``path`` 的实例只在内存里,算写成。"""
        if not self._path:
            return True
        if self._unreadable:
            return False
        from core.atomic_json import atomic_write_text

        out = [_HEADER]
        for ns, items in self._store.items():
            if items:
                out.append(f"\n## {_TITLES.get(ns, ns)}\n\n")
                out.extend(f"- {_say(e)} <!-- {_when(e.timestamp)} -->\n" for e in items.values())
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            atomic_write_text(self._path, "".join(out))
        except OSError as exc:
            logger.warning("笔记写不进 %s: %s", self._path, exc)
            return False
        self._seen = self._stat()
        return True

    def _evict_if_needed(self) -> None:
        """Remove oldest entries when max_entries is exceeded (caller holds lock)."""
        total = sum(len(ns) for ns in self._store.values())
        while total > self._max_entries and self._insertion_order:
            _, ns, key = self._insertion_order.pop(0)
            if ns in self._store and key in self._store[ns]:
                del self._store[ns][key]
                total -= 1

    @staticmethod
    def _read_config() -> Dict[str, Any]:
        try:
            import pathlib

            return json.loads((pathlib.Path(__file__).parents[2] / "config.json").read_text(encoding="utf-8"))
        except Exception:
            return {}


def _one_line(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return " ".join(text.replace("<!--", "").replace("-->", "").split())


def _say(entry: LongTermMemoryEntry) -> str:
    return f"{entry.key}: {entry.value}" if entry.value != "" else entry.key


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _parse_when(text: Optional[str]) -> float:
    try:
        return time.mktime(time.strptime((text or "").strip(), "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return 0.0


# ---------------------------------------------------------------------------
# Singleton accessor
# ---------------------------------------------------------------------------

_ltm_instance: Optional[LongTermMemory] = None
_ltm_lock = threading.Lock()


def get_long_term_memory() -> LongTermMemory:
    """Return the process-wide :class:`LongTermMemory` singleton."""
    global _ltm_instance
    if _ltm_instance is None:
        with _ltm_lock:
            if _ltm_instance is None:
                from core.data_paths import data_path

                _ltm_instance = LongTermMemory(path=data_path("memory", "MEMORY.md"))
                logger.debug("LongTermMemory singleton initialised")
    return _ltm_instance


def reset_long_term_memory() -> None:
    """Reset the singleton (for testing only)."""
    global _ltm_instance
    with _ltm_lock:
        _ltm_instance = None
