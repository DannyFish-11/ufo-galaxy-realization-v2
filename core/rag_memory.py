"""
聊过的话归 ``core/memory``;这里管**知识库**(你存的资料、论文、项目)和智能体的做事经验。
两边一起查的入口是 ``memory__recall``(``core/memory/tools.py``)。

RAGMemory — 检索增强记忆系统 (Knowledge Core 统一入口)
======================================================

**架构地位: OpenClawd 侧唯一知识访问入口 (Knowledge Core)**

本模块是 Galaxy/OpenClawd 系统中所有知识/记忆相关操作的规范化入口层。
所有 Agent、Planner 及上层组件应通过本模块访问知识，而不直接调用底层节点。

知识后端优先级（查询路径）:
  1. Node_105_UnifiedKnowledgeBase — 主多源知识后端/索引器
  2. Node_72_KnowledgeBase         — 轻量兼容/回退后端
  3. Node_80_MemorySystem (Memos)  — 长期记忆持久化来源
  4. 内部经验日志                   — 本地 RAGMemory 经验库

写入路径 (ingest_knowledge):
  - 优先写入 Node_105 (in-process)
  - 同时追加到本地经验日志，保证回退可用性

将分散的记忆/知识系统统一为一个可被 Agent 调用的 RAG 管道:

1. 经验记忆 (Experience Log):
   - Agent 每次执行的 Thought/Action/Observation 自动归档
   - 按 device_id / agent_name / timestamp 索引
   - 支持相似经验检索 (为 Agent 提供 Few-shot 参考)

2. 知识库检索 (Knowledge RAG):
   - 优先对接 Node_105_UnifiedKnowledgeBase (主后端)
   - 回退 Node_72_KnowledgeBase (兼容/轻量后端)
   - 向量相似性搜索 + 关键词混合
   - 返回最相关的知识片段注入到 Agent system_prompt

3. 知识写入 (Knowledge Ingestion):
   - ingest_knowledge() 方法写入统一知识流
   - 自主学习/记忆回写通过此接口归一化

4. 对话记忆 (Conversation):
   - 融合 ai_intent.ConversationMemory
   - 长短期记忆管理
   - 跨会话摘要

5. 学习积累 (Learning):
   - 从重复 pattern 中提取知识
   - 自动生成新工具/新规则建议
"""

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from core.data_paths import brought_over

logger = logging.getLogger("Galaxy.RAGMemory")


@dataclass
class ExperienceEntry:
    """Agent 执行经验条目"""

    experience_id: str = field(default_factory=lambda: str(uuid.uuid4())[:12])
    agent_name: str = ""
    device_id: str = ""
    instruction: str = ""
    steps: List[Dict] = field(default_factory=list)
    final_output: str = ""
    success: bool = True
    timestamp: float = field(default_factory=time.time)
    tags: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return {
            "experience_id": self.experience_id,
            "agent_name": self.agent_name,
            "device_id": self.device_id,
            "instruction": self.instruction,
            "steps": self.steps,
            "final_output": self.final_output,
            "success": self.success,
            "timestamp": self.timestamp,
            "tags": self.tags,
        }

    def to_text(self) -> str:
        """转换为可检索的文本"""
        step_texts = []
        for s in self.steps:
            step_texts.append(
                f"Thought: {s.get('thought', '')}\n"
                f"Action: {s.get('action', '')}\n"
                f"Observation: {s.get('observation', '')}"
            )
        return (
            f"Task: {self.instruction}\n"
            f"Agent: {self.agent_name}\n"
            f"Steps:\n" + "\n---\n".join(step_texts) + "\n"
            f"Result: {self.final_output}\n"
            f"Success: {self.success}"
        )


@dataclass
class KnowledgeChunk:
    """知识片段 — 统一知识核心标准结构

    所有知识后端（Node_105、Node_72、Node_80 等）返回的知识片段
    均规范化为此结构，保证上层消费者的一致性。

    字段说明:
        chunk_id       — 知识条目唯一 ID（来源后端的原始 ID）
        content        — 知识正文
        source         — 来源标识（如 "Node_105"、"Node_72"、文件路径、URL 等）
        source_type    — 来源类型分类（"node"、"file"、"url"、"memos"、"experience" 等）
        relevance_score — 与查询的相关性评分（0.0–1.0）
        tags           — 语义标签（用于过滤和检索增强）
        metadata       — 来源后端的扩展元数据
        timestamp      — 这条知识是什么时候收进来的（epoch 秒；0 = 后端没说）。渲染进 prompt 的标题里带着它
                         —— 模型看不见资料有多旧，就会把三年前的版本号当成现在的说出来

    ``chunk_id`` 是**回读把手**：它必须一路活到渲染进 prompt 的那段文字里
    （见 :meth:`RAGMemory.format_rag_context`），否则模型看到一段被截断的知识
    却没有任何办法把剩下的取回来 —— 那正是这个字段存在的理由。
    """

    chunk_id: str = ""
    content: str = ""
    source: str = ""  # 来源标识 (node_name, file_path, url)
    source_type: str = "node"  # 来源类型: node | file | url | memos | experience
    relevance_score: float = 0.0
    tags: List[str] = field(default_factory=list)
    metadata: Dict = field(default_factory=dict)
    timestamp: float = 0.0


def _epoch(value: Any) -> float:
    """后端给的时间(epoch 秒 / ISO 字符串)→ epoch 秒;认不出就是 0(不知道),不猜。"""
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            from datetime import datetime

            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts > 0 else "unknown"


class RAGMemory:
    """
    Knowledge Core — OpenClawd 侧统一知识访问入口
    ==============================================

    **架构地位**: 本类是 Galaxy/OpenClawd 系统中知识访问的唯一规范化入口。
    Agent、Planner 及高层组件应通过此类访问或写入知识，而不直接调用
    Node_105、Node_72 或 Node_80 等底层节点。

    功能整合:
    - 经验日志 (内存 + 文件持久化)
    - 知识库检索 (Node_105 主后端 → Node_72 回退)
    - 知识写入 (ingest_knowledge → Node_105 主后端)
    - 对话记忆 (对接 ai_intent)
    - 学习积累 (pattern → rule)

    主要公共 API:
        query_knowledge(query, top_k, sources) → List[KnowledgeChunk]
            检索相关知识片段，结果规范化为 KnowledgeChunk 格式。

        ingest_knowledge(content, source, source_type, tags, metadata) → str
            写入一条知识到统一知识流（优先 Node_105，保底内部日志）。

        enhance_agent_prompt(instruction, ...) → str
            综合 RAG 增强，返回可追加到 system_prompt 的上下文。

        log_experience(agent_name, instruction, steps, ...) → ExperienceEntry
            记录 Agent 执行经验（不经过外部节点，直接本地持久化）。

        recall_similar(instruction, top_k, ...) → List[ExperienceEntry]
            检索相似历史经验用于 Few-shot。

    命名空间/租户隔离:
    - 传入 namespace 参数时，按命名空间读写，互不干扰
    - 不传 namespace 则使用全局（默认）行为，兼容现有代码
    """

    def __init__(self, data_dir: str = None, namespace: str = ""):
        self._namespace = namespace or ""
        in_program = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "rag_memory")
        self._data_dir = data_dir or brought_over("rag_memory", in_program)
        # 若有命名空间，使用独立子目录
        if self._namespace:
            self._data_dir = os.path.join(self._data_dir, "ns_" + self._namespace)
        os.makedirs(self._data_dir, exist_ok=True)

        # 统计 (必须在 _load_experiences 之前初始化)
        self._stats = {"experiences_total": 0, "queries_total": 0, "patterns_learned": 0}

        # 经验库 (内存 + 文件)
        self._experiences: List[ExperienceEntry] = []
        self._load_experiences()

        # 学习到的 patterns
        self._patterns: List[Dict] = []

    @staticmethod
    def namespace_for(device_id: str = "", worker_id: str = "") -> str:
        """从 device_id 或 worker_id 推导 namespace 字符串"""
        if device_id:
            return f"device_{device_id}"
        if worker_id:
            return f"worker_{worker_id}"
        return ""

    # ================================================================
    # 经验记录
    # ================================================================

    def log_experience(
        self,
        agent_name: str,
        instruction: str,
        steps: List[Dict],
        final_output: str,
        success: bool,
        device_id: str = "",
        tags: List[str] = None,
    ) -> ExperienceEntry:
        """记录一次 Agent 执行经验"""
        entry = ExperienceEntry(
            agent_name=agent_name,
            device_id=device_id,
            instruction=instruction,
            steps=steps,
            final_output=final_output,
            success=success,
            tags=tags or [],
        )
        self._experiences.append(entry)
        self._stats["experiences_total"] += 1

        # 持久化
        self._save_experience(entry)

        # 检查 patterns
        self._detect_patterns(entry)

        logger.info(f"Experience logged: {entry.experience_id} " f"[{agent_name}] success={success}")
        return entry

    def recall_similar(self, instruction: str, top_k: int = 3, device_id: str = "") -> List[ExperienceEntry]:
        """检索相似经验 (N-gram + 关键词匹配 + 时间权重)"""
        self._stats["queries_total"] += 1

        if not self._experiences:
            return []

        # 关键词提取 (空格分词 + 中文 2-gram)
        keywords = set()
        for w in instruction.lower().split():
            if len(w) > 1:
                keywords.add(w)
        # 中文 2-gram / 3-gram
        for n in (2, 3):
            for i in range(len(instruction) - n + 1):
                gram = instruction[i : i + n]
                if not gram.isspace():
                    keywords.add(gram.lower())

        scored = []
        for exp in self._experiences:
            score = 0.0
            exp_text = (exp.instruction + " " + exp.agent_name + " " + " ".join(exp.tags)).lower()

            # 关键词匹配
            for kw in keywords:
                if kw in exp_text:
                    score += 10.0

            # 设备匹配加分
            if device_id and exp.device_id == device_id:
                score += 5.0

            # 成功经验加分
            if exp.success:
                score += 3.0

            # 时间衰减 (越近越好)
            age_hours = (time.time() - exp.timestamp) / 3600
            score *= max(0.1, 1.0 - age_hours / (24 * 30))  # 30天衰减到10%

            if score > 0:
                scored.append((score, exp))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [exp for _, exp in scored[:top_k]]

    def format_few_shot_context(self, instruction: str, top_k: int = 2, device_id: str = "") -> str:
        """将相似经验格式化为 Few-shot Context, 可注入 Agent system_prompt"""
        similar = self.recall_similar(instruction, top_k, device_id)
        if not similar:
            return ""

        sections = []
        for i, exp in enumerate(similar):
            sections.append(
                f"--- Past Experience {i+1} (success={exp.success}) ---\n"
                f"Task: {exp.instruction}\n"
                f"Steps taken: {len(exp.steps)}\n"
                f"Outcome: {exp.final_output[:200]}"
            )

        return "\n\nRELEVANT PAST EXPERIENCES (for reference):\n" + "\n\n".join(sections) + "\n"

    # ================================================================
    # 知识库检索
    # ================================================================

    async def query_knowledge(self, query: str, top_k: int = 5, sources: List[str] = None) -> List[KnowledgeChunk]:
        """
        从知识库检索相关片段 (Knowledge Core 查询入口)

        查询路径（优先级顺序）:
        1. Node_105_UnifiedKnowledgeBase — 主多源知识后端
        2. Node_72_KnowledgeBase         — 兼容/回退后端
        3. Node_80 Memos                 — 长期记忆来源

        Args:
            query:   查询文本
            top_k:   最多返回的知识片段数量
            sources: 只要这几类（``KnowledgeEntry.source_type``，如 ``["academic"]``）；只有主后端
                     分得清类别，所以给了它就不再问回退后端。None 表示查全部

        Returns:
            规范化的 KnowledgeChunk 列表，按相关性降序排列。
        """
        chunks = []

        # ── 1. Node_105 (UnifiedKnowledgeBase) — 主后端 ──────────────────
        try:
            from nodes.Node_105_UnifiedKnowledgeBase.main import kb as node105_kb

            only = (list(sources),) if sources else ()
            results = await asyncio.to_thread(node105_kb.search_hybrid, query, top_k, *only)
            for r in results or []:
                chunks.append(
                    KnowledgeChunk(
                        chunk_id=getattr(r, "id", ""),
                        content=getattr(r, "content", ""),
                        source="Node_105",
                        source_type=getattr(r, "source_type", "node"),
                        relevance_score=0.8,
                        tags=list(getattr(r, "metadata", {}).get("tags", [])),
                        metadata=getattr(r, "metadata", {}),
                        timestamp=_epoch(getattr(r, "timestamp", 0)),
                    )
                )
        except Exception as e:
            logger.debug(f"Node_105 query failed: {e}")

        # ── 2. Node_72 (KnowledgeBase) — 兼容/回退后端 ───────────────────
        if len(chunks) < top_k and not sources:
            try:
                from nodes.Node_72_KnowledgeBase.knowledge_base_system import KnowledgeBaseSystem

                kb72 = KnowledgeBaseSystem()
                results = kb72.search(query, top_k=top_k - len(chunks))
                for r in results or []:
                    # KnowledgeBaseSystem.search() 返回 KnowledgeEntry dataclass
                    if hasattr(r, "content"):
                        content = r.content
                        meta = getattr(r, "metadata", {}) or {}
                        entry_id = getattr(r, "id", "")
                        stamp = _epoch(getattr(r, "timestamp", 0))
                    else:
                        # 兼容旧版本返回 dict 的情况 (已弃用，未来将移除)
                        logger.debug("Node_72 returned dict instead of KnowledgeEntry (deprecated path)")
                        content = r.get("content", r.get("text", ""))
                        meta = r.get("metadata", {})
                        entry_id = r.get("id", "")
                        stamp = _epoch(r.get("timestamp", 0))
                    chunks.append(
                        KnowledgeChunk(
                            chunk_id=entry_id,
                            content=content,
                            source="Node_72",
                            source_type="node",
                            relevance_score=meta.get("score", 0.0),
                            tags=list(meta.get("tags", [])),
                            metadata=meta,
                            timestamp=stamp,
                        )
                    )
            except Exception as e:
                logger.debug(f"Node_72 query failed: {e}")

        # ── 3. Node_80 Memos — 长期记忆来源 ──────────────────────────────
        if len(chunks) < top_k and not sources:
            try:
                import httpx

                from core.internal_auth import internal_headers_for  # noqa: PLC0415

                _url = "http://localhost:8080/memory/recall"
                async with httpx.AsyncClient(timeout=5) as client:
                    response = await client.post(
                        _url,
                        headers=internal_headers_for(_url),
                        json={"query": query, "limit": top_k - len(chunks)},
                    )
                    if response.status_code == 200:
                        data = response.json()
                        for mem in data.get("memories", []):
                            chunks.append(
                                KnowledgeChunk(
                                    chunk_id=mem.get("id", ""),
                                    content=mem.get("content", ""),
                                    source="Node_80_Memos",
                                    source_type="memos",
                                    relevance_score=mem.get("relevance_score", 0.5),
                                    tags=mem.get("tags", []),
                                    metadata=mem.get("metadata", {}),
                                    timestamp=_epoch(mem.get("created_at") or mem.get("timestamp")),
                                )
                            )
            except Exception as e:
                logger.debug(f"Node_80 memory recall failed: {e}")

        return chunks[:top_k]

    #: 单条知识渲染进 prompt 的字符预算。超出部分不会消失，只是不在这一屏里
    #: —— 用 :meth:`read_knowledge`（工具名 ``knowledge__read``）按 chunk_id 取回。
    RAG_CONTEXT_PREVIEW_CHARS = 500

    #: ``read_knowledge`` 单次返回的字符上限。回读的意义是把够不着的内容取回来，
    #: 不是把整篇塞进上下文 —— 所以它自己也分页，并如实报还剩多少。
    READ_KNOWLEDGE_PAGE_CHARS = 4000

    def read_knowledge(
        self,
        chunk_id: str,
        offset: int = 0,
        limit: int = 0,
    ) -> Dict[str, Any]:
        """按 ``chunk_id`` 把知识条目的**原文**取回来（检索的逆向路径）。

        为什么需要它
        ------------
        检索给的是**候选**：一段按相似度排出来的文本 + 一个分数。而
        :mod:`core.semantic_anchoring` 定的规矩是——会改变控制流的读取不能从
        检索到的散文里反解结构。可当模型确实需要看这条知识的**全文**时，此前
        它唯一能做的是换个说法再检索一次，然后祈祷这次命中的片段包含所需内容。

        本方法给的是另一条路：**从候选回到证据**。``chunk_id`` 是把手，
        它在 :meth:`format_rag_context` 渲染出的每一段里都在。

        查询顺序与 :meth:`query_knowledge` 一致
        ----------------------------------------
        1. ``Node_105_UnifiedKnowledgeBase`` —— 主后端，按 id 直查（``knowledge_entries``
           就是 ``Dict[str, KnowledgeEntry]``，全文原样留着）；
        2. 本地经验日志 —— 保底后端。``ingest_knowledge`` 无论 Node_105 成没成功
           都会往这里同步写一份（``final_output`` 即全文），所以主后端不在时仍能回读。

        两处都找不到时**明说找不到**，不返回空串冒充"这条是空的"——那会让模型
        以为自己读到了全部。

        Args:
            chunk_id: 检索结果里的条目 ID（``KnowledgeChunk.chunk_id``）。
            offset:   从原文的第几个字符开始读；负数按 0 处理。
            limit:    本次最多读多少字符；``<=0`` 时用 [READ_KNOWLEDGE_PAGE_CHARS]。

        Returns:
            ``{"success": bool, "chunk_id", "content", "offset", "returned_chars",
            "total_chars", "remaining_chars", "has_more", "source", "source_type",
            "backend"}``；失败时带 ``"error"``。
        """
        if not chunk_id:
            return {"success": False, "error": "read_knowledge requires a non-empty chunk_id"}

        offset = max(0, int(offset or 0))
        limit = int(limit or 0)
        if limit <= 0:
            limit = self.READ_KNOWLEDGE_PAGE_CHARS

        full_text = ""
        source = ""
        source_type = ""
        backend = ""

        # ── 1. Node_105 —— 主后端，按 id 直查 ────────────────────────────
        try:
            from nodes.Node_105_UnifiedKnowledgeBase.main import kb as node105_kb

            # 一小段,或一整份资料(``knowledge__list`` 给的 id)
            entry = node105_kb.knowledge_entries.get(chunk_id) or node105_kb.whole(chunk_id)
            if entry is not None:
                full_text = getattr(entry, "content", "") or ""
                source = getattr(entry, "source", "") or "Node_105"
                source_type = getattr(entry, "source_type", "") or "node"
                backend = "Node_105"
        except Exception as exc:  # noqa: BLE001 — 主后端不可用不该让回读整体失败
            logger.debug(f"read_knowledge: Node_105 lookup failed: {exc}")

        # ── 2. 本地经验日志 —— 保底后端 ──────────────────────────────────
        if not full_text:
            for exp in reversed(self._experiences):
                if getattr(exp, "experience_id", "") != chunk_id:
                    continue
                full_text = getattr(exp, "final_output", "") or ""
                source = getattr(exp, "agent_name", "") or "experience"
                source_type = "experience"
                backend = "experience_log"
                break

        if not full_text:
            return {
                "success": False,
                "chunk_id": chunk_id,
                "error": (
                    f"知识条目 '{chunk_id}' 在 Node_105 与本地经验日志中都没有找到。"
                    "它可能来自一个不支持按 id 回读的后端，或者已被清理。"
                ),
            }

        total = len(full_text)
        if offset >= total:
            window = ""
        else:
            window = full_text[offset : offset + limit]
        consumed = offset + len(window)
        remaining = max(0, total - consumed)

        return {
            "success": True,
            "chunk_id": chunk_id,
            "content": window,
            "offset": offset,
            "returned_chars": len(window),
            "total_chars": total,
            "remaining_chars": remaining,
            "has_more": remaining > 0,
            "next_offset": consumed if remaining > 0 else None,
            "source": source,
            "source_type": source_type,
            "backend": backend,
        }

    def format_rag_context(self, chunks: List[KnowledgeChunk]) -> str:
        """将知识片段格式化为 RAG Context。

        **截断必须留下把手** —— 这里修的是一个真实缺陷：此前这段代码是
        ``chunk.content[:500]``，于是超过 500 字符的知识被**静默切掉**：

        * 没有任何标记，模型察觉不到自己看的是残篇；
        * ``chunk_id`` 没有渲染出来，就算有回读工具也没有把手；
        * 而且根本没有回读工具 —— 剩下的部分在存储里好好的，模型够不着。

        这与本仓会话侧的保证正好相反：会话历史压缩后可以用
        ``context__query_memory`` 按段号把原文查回来（压缩是可逆的）。
        知识侧却是不可逆的截断。同一个系统里，两条链对"截断"给的承诺不一致。

        所以这里三件事一起做：**标出被截**、**给出把手**、**说明怎么取回**。
        剩余字符数也一并给出 —— 模型据此判断值不值得再花一次调用。
        """
        if not chunks:
            return ""

        limit = self.RAG_CONTEXT_PREVIEW_CHARS
        sections = []
        for i, chunk in enumerate(chunks):
            body = chunk.content or ""
            header = f"[{i+1}] (source: {chunk.source}, score: {chunk.relevance_score:.2f}"
            if chunk.chunk_id:
                header += f", id: {chunk.chunk_id}"
            # 收进来的时间:没有它,模型分不出这是新资料还是三年前的(见 KnowledgeChunk.timestamp)
            header += f", recorded: {_when(chunk.timestamp)})"

            if len(body) > limit:
                remaining = len(body) - limit
                body_text = body[:limit]
                if chunk.chunk_id:
                    tail = (
                        f"\n… [已截断，还有 {remaining} 字符。"
                        f'用 knowledge__read(chunk_id="{chunk.chunk_id}") 取回全文]'
                    )
                else:
                    # 没有 id 就取不回来 —— 这一点必须说出来，而不是让模型
                    # 以为自己看到的是全部。
                    tail = f"\n… [已截断，还有 {remaining} 字符；该来源未提供可回读的 id]"
                body_text += tail
            else:
                body_text = body

            sections.append(f"{header}\n{body_text}")

        return "\n\nRELEVANT KNOWLEDGE:\n" + "\n\n".join(sections) + "\n"

    def ingest_knowledge(
        self,
        content: str,
        source: str = "direct",
        source_type: str = "text",
        tags: List[str] = None,
        metadata: Dict = None,
    ) -> str:
        """
        写入一条知识到统一知识流 (Knowledge Core 写入入口)

        这是 Agent、自主学习模块及外部组件向 Knowledge Core 写入知识的
        规范化接口。调用方无需直接操作 Node_105 或 Node_72。

        写入路径:
          1. 尝试写入 Node_105_UnifiedKnowledgeBase (主后端，in-process)
          2. 无论 Node_105 是否成功，都同步写入本地经验日志（保底可用性）；同一来源的同一段话只记一次

        Args:
            content:     知识正文
            source:      来源标识（如 "autonomous_learning"、文件路径、URL 等）
            source_type: 来源类型（"text"、"file"、"url"、"memos"、"experience" 等）
            tags:        语义标签列表
            metadata:    扩展元数据

        Returns:
            写入成功的条目 ID（来自 Node_105 或本地经验日志）
        """
        tags = tags or []
        metadata = metadata or {}
        entry_id = ""

        # ── 1. 写入 Node_105 (主后端，in-process) ────────────────────────
        try:
            from nodes.Node_105_UnifiedKnowledgeBase.main import kb as node105_kb

            entry_id = node105_kb.ingest_knowledge(
                content=content,
                source=source,
                source_type=source_type,
                tags=tags,
                metadata=metadata,
            )
            logger.info(f"Knowledge ingested to Node_105: {entry_id} (source={source})")
        except Exception as e:
            logger.debug(f"Node_105 ingest failed, falling back to local log: {e}")

        # ── 2. 同步写入本地经验日志（保底） ──────────────────────────────
        for logged in self._experiences:
            if logged.agent_name == source and logged.final_output == content:
                return entry_id or logged.experience_id
        experience_entry = self.log_experience(
            agent_name=source,
            instruction=f"[ingest:{source_type}] {content[:120]}",
            steps=[
                {
                    "thought": "Knowledge ingested into unified knowledge flow",
                    "action": "ingest_knowledge",
                    "observation": content,
                }
            ],
            final_output=content,
            success=True,
            tags=["knowledge_ingestion", source_type] + tags,
        )
        if not entry_id:
            entry_id = experience_entry.experience_id

        return entry_id

    # ================================================================
    # 对话记忆 (桥接)
    # ================================================================

    async def get_conversation_context(self, session_id: str, max_turns: int = 10) -> List[Dict]:
        """获取对话记忆 (桥接 ai_intent)"""
        try:
            from core.ai_intent import get_conversation_memory

            memory = get_conversation_memory()
            return await memory.get_context(session_id, max_turns)
        except Exception as exc:
            # 空列表与"这是个全新会话"完全无法区分:桥接一旦坏掉,调用方会以为
            # 对话没有历史而照常作答,而不是发现记忆读取失败了。
            logger.warning(
                "获取对话上下文失败(session_id=%s): %s;按空上下文返回",
                session_id,
                exc,
            )
            return []

    # ================================================================
    # 学习 & Pattern 检测
    # ================================================================

    @staticmethod
    def _extract_prefix(instruction: str, max_chars: int = 6) -> str:
        """提取指令前缀 (支持中文: 取前N个字符; 英文: 取前3个词)"""
        stripped = instruction.strip().lower()
        words = stripped.split()
        if len(words) >= 3 and all(ord(c) < 128 for c in words[0]):
            return " ".join(words[:3])
        return stripped[:max_chars]

    def _detect_patterns(self, entry: ExperienceEntry):
        """从经验中检测重复 pattern"""
        if len(self._experiences) < 3:
            return

        # 统计相同指令前缀的出现次数
        prefix = self._extract_prefix(entry.instruction)
        similar_count = sum(1 for e in self._experiences if self._extract_prefix(e.instruction) == prefix)

        if similar_count >= 3:
            # 检查是否已有此 pattern
            for p in self._patterns:
                if p.get("prefix") == prefix:
                    p["count"] = similar_count
                    return

            # 新 pattern
            pattern = {
                "pattern_id": str(uuid.uuid4())[:8],
                "prefix": prefix,
                "count": similar_count,
                "success_rate": sum(
                    1 for e in self._experiences if " ".join(e.instruction.split()[:3]).lower() == prefix and e.success
                )
                / similar_count,
                "suggested_optimization": self._suggest_optimization(prefix),
                "detected_at": time.time(),
            }
            self._patterns.append(pattern)
            self._stats["patterns_learned"] += 1
            logger.info(f"Pattern detected: '{prefix}' ({similar_count} occurrences)")

    def _suggest_optimization(self, prefix: str) -> str:
        """根据 pattern 生成优化建议"""
        matching = [e for e in self._experiences if self._extract_prefix(e.instruction) == prefix]
        if not matching:
            return ""

        # 找最常见的工具组合
        tool_counts: Dict[str, int] = {}
        for e in matching:
            for s in e.steps:
                action = s.get("action", "")
                if action:
                    tool_counts[action] = tool_counts.get(action, 0) + 1

        if tool_counts:
            top_tools = sorted(tool_counts.items(), key=lambda x: x[1], reverse=True)[:3]
            return f"Common tools: {', '.join(t for t, _ in top_tools)}. Consider creating a template."
        return ""

    def get_learned_patterns(self) -> List[Dict]:
        return self._patterns

    # ================================================================
    # 持久化
    # ================================================================

    def _save_experience(self, entry: ExperienceEntry):
        """追加保存经验到文件"""
        try:
            log_file = os.path.join(self._data_dir, "experiences.jsonl")
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
        except Exception as e:
            logger.warning(f"Experience save failed: {e}")

    def _load_experiences(self):
        """从文件加载历史经验"""
        log_file = os.path.join(self._data_dir, "experiences.jsonl")
        if not os.path.exists(log_file):
            return

        try:
            with open(log_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        data = json.loads(line)
                        self._experiences.append(
                            ExperienceEntry(
                                experience_id=data.get("experience_id", ""),
                                agent_name=data.get("agent_name", ""),
                                device_id=data.get("device_id", ""),
                                instruction=data.get("instruction", ""),
                                steps=data.get("steps", []),
                                final_output=data.get("final_output", ""),
                                success=data.get("success", True),
                                timestamp=data.get("timestamp", 0),
                                tags=data.get("tags", []),
                            )
                        )
            self._stats["experiences_total"] = len(self._experiences)
            logger.info(f"Loaded {len(self._experiences)} historical experiences")
        except Exception as e:
            logger.warning(f"Experience load failed: {e}")

    # ================================================================
    # 综合 RAG 增强
    # ================================================================

    async def enhance_agent_prompt(
        self,
        instruction: str,
        device_id: str = "",
        include_experience: bool = True,
        include_knowledge: bool = True,
    ) -> str:
        """
        综合 RAG 增强 — 返回可追加到 system_prompt 的上下文

        这是 Agent 调用的主入口:
        1. 检索相似经验 (Few-shot)
        2. 检索相关知识 (RAG)
        3. 拼接为增强上下文
        """
        parts = []

        if include_experience:
            few_shot = self.format_few_shot_context(instruction, top_k=2, device_id=device_id)
            if few_shot:
                parts.append(few_shot)

        if include_knowledge:
            chunks = await self.query_knowledge(instruction, top_k=3)
            rag_ctx = self.format_rag_context(chunks)
            if rag_ctx:
                parts.append(rag_ctx)

        return "\n".join(parts)

    def get_stats(self) -> Dict:
        return {
            **self._stats,
            "experiences_in_memory": len(self._experiences),
            "patterns_total": len(self._patterns),
        }


# ============================================================================
# 单例
# ============================================================================


def knowledge_store() -> Any:
    """知识库本体(``core/knowledge_store.py``)。与节点 Node_105 共用一份。"""
    from nodes.Node_105_UnifiedKnowledgeBase.main import kb

    return kb


_rag_instance: Optional[RAGMemory] = None
_rag_ns_instances: Dict[str, RAGMemory] = {}


def get_rag_memory(namespace: str = "") -> RAGMemory:
    """
    获取 RAGMemory 实例。

    Args:
        namespace: 命名空间字符串（如 device_id 或 worker_id）。
                   为空时返回全局单例，保持向后兼容。
    """
    global _rag_instance
    if not namespace:
        if _rag_instance is None:
            _rag_instance = RAGMemory()
        return _rag_instance

    if namespace not in _rag_ns_instances:
        _rag_ns_instances[namespace] = RAGMemory(namespace=namespace)
    return _rag_ns_instances[namespace]


def get_rag_memory_for_device(device_id: str) -> RAGMemory:
    """便捷函数：按 device_id 获取隔离的 RAGMemory 实例"""
    ns = RAGMemory.namespace_for(device_id=device_id)
    return get_rag_memory(namespace=ns)


def get_rag_memory_for_worker(worker_id: str) -> RAGMemory:
    """便捷函数：按 worker_id 获取隔离的 RAGMemory 实例"""
    ns = RAGMemory.namespace_for(worker_id=worker_id)
    return get_rag_memory(namespace=ns)
