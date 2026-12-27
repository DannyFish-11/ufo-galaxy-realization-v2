"""模型手里的知识库工具:存(``knowledge__add``)、看(``list``)、删(``forget``)、按 id 取原文(``read``)。

查不在这里 —— 查就一件 ``memory__recall``:聊过的话、存的论文、你自己的资料一起查,每条说明出自哪里
(``core/memory/tools.py``)。存放在 ``core/knowledge_store.py``。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger("Galaxy.KnowledgeTools")

#: 一次存一个文件夹时最多几个文件;超了照实说。
FOLDER_MAX = 200
_READABLE = {".pdf", ".docx", ".pptx", ".txt", ".md", ".markdown", ".rst", ".html", ".htm", ".csv", ".json", ".log"}
_KINDS = {"academic": "论文", "github": "GitHub 项目", "file": "你存的文件", "url": "你存的网页", "text": "你存的文字"}

KNOWLEDGE_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "knowledge__add",
            "description": (
                "把一份资料存进知识库:电脑上的文件或文件夹(PDF、Word、PPT、网页、文本)、一个网址,或一大段文字。"
                "对方说「把这个存进知识库 / 记住这份资料」时用。存好后 memory__recall 就能查到。同一份不会重复存,"
                "改过的会换成新的。arXiv 论文用 academic__arxiv_read(ingest=true);一两句的事实用 memory__save。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "文件或文件夹的完整路径,或网址"},
                    "text": {"type": "string", "description": "直接给文字时填这个(source 不填)"},
                    "title": {"type": "string", "description": "叫什么名字;不填就用文件名或网页标题"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "knowledge__list",
            "description": "知识库里存着哪些资料(名字、种类、存的日期、id),新的在前。",
            "parameters": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "description": "最多列几份,默认 30"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "knowledge__forget",
            "description": "从知识库里删掉一份资料。只删存的这份,不动原文件。",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string", "description": "资料的名字、id 或来源,照抄 knowledge__list"}},
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "knowledge__read",
            "description": (
                "按 id 把知识库里的**原文**取回来:一小段,或一整份资料(knowledge__list 给的 id)。"
                "检索(memory__recall / academic__recall 以及自动注入的 RELEVANT KNOWLEDGE)给的是候选:"
                "一段按相似度排出来的文本,而且超长时只渲染前一段。看到 [已截断,还有 N 字符] 时,用那段文字"
                "里给出的 id 调用本工具把剩下的读回来 —— 不要靠换个说法再检索一次去碰运气,"
                "那既不保证命中同一条,也读不到这一条的其余部分。想看某一段的上下文:id 末尾的数字是第几段,加减一就是邻段。"
                "内容很长时本工具也分页:按返回的 next_offset 继续读。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "chunk_id": {"type": "string", "description": "检索结果里给出的条目 id(渲染为 'id: xxx')"},
                    "offset": {
                        "type": "integer",
                        "description": "从原文第几个字符开始读,默认 0;续读时填上一次返回的 next_offset",
                    },
                    "limit": {"type": "integer", "description": "本次最多读多少字符,默认 4000"},
                },
                "required": ["chunk_id"],
            },
        },
    },
]


async def dispatch_knowledge_tool(action: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    handler = {"add": _add, "list": _list, "forget": _forget, "read": _read}.get(action)
    if handler is None:
        return {
            "success": False,
            "error": f"Unknown knowledge action: '{action}'. Valid actions: add, list, forget, read.",
        }
    try:
        return await handler(dict(arguments or {}))
    except ValueError as exc:  # 读不出文字、网页打不开:话是说给人听的
        return {"success": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — 工具失败要回到对话里说清楚,不打断
        logger.warning("knowledge__%s 失败: %s", action, exc)
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}


async def _store():
    from core.rag_memory import knowledge_store

    return await asyncio.to_thread(knowledge_store)  # 第一次要建库、可能还要把旧的带过来


# ── 存 ──────────────────────────────────────────────────────────────────────


async def _add(args: Dict[str, Any]) -> Dict[str, Any]:
    from core.memory_provenance import ORIGIN_KEY

    source, text, title = (str(args.get(k) or "").strip() for k in ("source", "text", "title"))
    kb = await _store()
    if text and not source:
        from core.memory.tools import looks_secret, origin_now

        if looks_secret(text):
            return {"success": False, "error": "这里面像是有密码或密钥,不存;密钥请填到面板的「供应商与密钥」"}
        title = title or text.splitlines()[0][:30]
        origin = {ORIGIN_KEY: origin_now() or "unknown"}
        done = await asyncio.to_thread(kb.add_document, text, "chat", "text", title=title, metadata=origin)
        return {"success": True, "result": _said(done)}
    if not source:
        return {"success": False, "error": "要给 source(文件、文件夹、网址)或 text(一段文字)"}
    outside = {ORIGIN_KEY: "external"}
    if re.match(r"https?://", source, re.I):
        return {"success": True, "result": _said(await kb.add_from_url(source, outside, title))}
    path = Path(source.strip("\"'")).expanduser()
    if path.is_dir():
        return await asyncio.to_thread(_add_folder, kb, path, outside)
    return {"success": True, "result": _said(await kb.add_from_file(str(path), outside, title))}


def _add_folder(kb: Any, folder: Path, metadata: Dict[str, Any]) -> Dict[str, Any]:
    from core.fs_walk import iter_tree_files

    files = [p for p in iter_tree_files(folder, skip_hidden=True) if p.suffix.lower() in _READABLE]
    count = {"new": 0, "updated": 0, "same": 0}
    failed = []
    for path in files[:FOLDER_MAX]:
        try:
            count[kb.add_file(str(path), metadata)["status"]] += 1
        except (ValueError, OSError) as exc:
            failed.append(f"{path.name}: {exc}")
    result: Dict[str, Any] = {"新存": count["new"], "换成新的": count["updated"], "本来就有": count["same"]}
    if failed:
        result["没存成"] = failed[:20] + ([f"……另外还有 {len(failed) - 20} 个"] if len(failed) > 20 else [])
    if len(files) > FOLDER_MAX:
        result["没存完"] = f"里面有 {len(files)} 个能读的文件,一次最多 {FOLDER_MAX} 个;其余的按子文件夹分开存"
    if not files:
        return {"success": False, "error": f"这个文件夹里没有能读的文件(认 {' '.join(sorted(_READABLE))})"}
    return {
        "success": bool(sum(count.values())),
        "result": result,
        **({} if sum(count.values()) else {"error": failed[0]}),
    }


def _said(done: Dict[str, Any]) -> Dict[str, Any]:
    how = {"new": "存好了", "same": "本来就存着,没有重复存", "updated": "内容变了,换成了新的"}[done["status"]]
    return {"said": how, "title": done["title"], "id": done["id"], "parts": done["parts"]}


# ── 看 / 删 / 取原文 ─────────────────────────────────────────────────────────


async def _list(args: Dict[str, Any]) -> Dict[str, Any]:
    docs = await asyncio.to_thread((await _store()).documents)
    limit = max(1, min(_int(args.get("limit"), 30), 200))
    rows = [
        {"title": d["title"], "kind": _KINDS.get(d["kind"], d["kind"]), "id": d["id"], "saved": _day(d["ts"])}
        for d in docs[:limit]
    ]
    return {"success": True, "result": {"total": len(docs), "documents": rows}}


async def _forget(args: Dict[str, Any]) -> Dict[str, Any]:
    key = str(args.get("key") or "").strip()
    kb = await _store()
    gone = await asyncio.to_thread(kb.remove, key)
    if gone:
        return {"success": True, "result": {"forgotten": gone}}
    names = [d["title"] for d in await asyncio.to_thread(kb.documents)][:30]
    return {"success": False, "error": f"没有叫「{key}」的资料", "have": names}


async def _read(args: Dict[str, Any]) -> Dict[str, Any]:
    from core.rag_memory import get_rag_memory

    chunk_id = str(args.get("chunk_id") or "").strip()
    if not chunk_id:
        return {"success": False, "error": "knowledge__read requires 'chunk_id' argument"}
    offset, limit = _int(args.get("offset"), 0), _int(args.get("limit"), 0)
    return await asyncio.to_thread(get_rag_memory().read_knowledge, chunk_id, offset, limit)


# ── 给 memory__recall 用:一条资料怎么说自己出自哪里 ──────────────────────────


def cite(entry: Any) -> Dict[str, Any]:
    meta = entry.metadata or {}
    where = f"{_KINDS.get(entry.source_type, '知识库')}《{meta.get('title') or entry.source}》"
    if int(meta.get("parts") or 1) > 1:
        where += f"第 {meta.get('part')}/{meta['parts']} 段"
    row = {"content": entry.content[:1000], "from": where, "id": entry.id, "when": _day(entry.timestamp)}
    address = str(meta.get("url") or entry.source)
    if address.startswith("academic://arXiv/"):
        address = "https://arxiv.org/abs/" + address.split("/")[-1].split("#")[0]
    if os.path.isabs(address) or "://" in address:
        row["where"] = address
    return row


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""


def _int(value: Any, default: int) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


__all__ = ["KNOWLEDGE_TOOLS", "cite", "dispatch_knowledge_tool"]
