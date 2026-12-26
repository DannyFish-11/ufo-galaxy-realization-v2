"""
Node 105: Unified Knowledge Base
==================================
统一知识库管理系统

功能：
1. 统一数据源（本地文件、URL、GitHub、Memos）
2. 增强 RAG（多种 Embedding 模型和向量数据库）
3. 代码知识库（代码问答和语义搜索）
4. 混合搜索（关键词 + 向量）

作者：Manus AI
日期：2026-01-22
"""

import os
import json
import logging
import time
import hashlib
import asyncio
import httpx
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, asdict
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import subprocess
from core.provider_registry import default_model
from nodes.common.cors_config import get_cors_origins
from core.atomic_json import atomic_write_json
from nodes.common.url_guard import guarded_async_client

logger = logging.getLogger("Galaxy.Node105KB")

# ============================================================================
# Knowledge Core 角色声明
# ============================================================================

# Node_105 是 Galaxy/OpenClawd Knowledge Core 的主多源知识后端/索引器。
# 上层组件（RAGMemory、OpenClawd、Planner）应通过 RAGMemory 访问本节点，
# 而不直接调用 kb 全局实例（测试和内部集成除外）。
KNOWLEDGE_CORE_ROLE = "primary_backend"

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 105 - Unified Knowledge Base", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_105_UnifiedKnowledgeBase")

# ============================================================================
# 数据模型
# ============================================================================

@dataclass
class KnowledgeEntry:
    """知识条目"""
    id: str
    content: str
    source_type: str  # file, url, github, memos
    source: str
    metadata: Dict[str, Any]
    embedding: Optional[List[float]] = None
    timestamp: float = 0.0

class AddKnowledgeRequest(BaseModel):
    source_type: str  # file, url, github, memos
    source: str
    content: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

class SearchRequest(BaseModel):
    query: str
    top_k: int = 5
    search_type: str = "hybrid"  # keyword, vector, hybrid

class AskRequest(BaseModel):
    question: str
    top_k: int = 3

# ============================================================================
# 统一知识库系统
# ============================================================================

class UnifiedKnowledgeBase:
    """统一知识库系统（Node 105）

    支持向量检索后端（ChromaDB / Qdrant / 本地关键词），通过
    KB_VECTOR_BACKEND 环境变量配置，不可用时自动降级为关键词搜索。
    """

    def __init__(self, persist_dir: str = "./unified_kb"):
        self.persist_dir = persist_dir
        self.knowledge_entries: Dict[str, KnowledgeEntry] = {}

        os.makedirs(persist_dir, exist_ok=True)

        # 初始化向量后端（自动检测并降级）
        self._backend = None
        try:
            from core.vector_backend import create_vector_backend
            self._backend = create_vector_backend(
                chroma_persist_dir=os.path.join(persist_dir, "chroma_db"),
            )
            _mode = getattr(self._backend, "name", "local")
        except Exception as exc:
            logger.debug("Fallback triggered: %s", exc)
            _mode = "local"
            logger.warning(f"vector_backend 加载失败: {exc}，使用关键词搜索")

        # use_mock 为 False 表示向量后端可用
        self.use_mock = not getattr(self._backend, "is_vector_mode", False)

        # 加载已有知识
        self._load_knowledge()

        logger.info(f"统一知识库已初始化 (向量后端: {_mode}, 向量模式: {not self.use_mock})")
    
    def _load_knowledge(self):
        """加载已有知识"""
        kb_file = os.path.join(self.persist_dir, "knowledge.json")
        if os.path.exists(kb_file):
            try:
                with open(kb_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    for entry_dict in data:
                        entry = KnowledgeEntry(**entry_dict)
                        self.knowledge_entries[entry.id] = entry
                logger.info(f"已加载 {len(self.knowledge_entries)} 条知识")
            except Exception as e:
                logger.warning(f"加载知识失败: {e}")
    
    def _save_knowledge(self):
        """保存知识到磁盘，并同步到向量后端"""
        kb_file = os.path.join(self.persist_dir, "knowledge.json")
        try:
            data = [asdict(entry) for entry in self.knowledge_entries.values()]
            atomic_write_json(kb_file, data, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"保存知识失败: {e}")
    
    def _generate_id(self, content: str, source: str) -> str:
        """生成唯一 ID"""
        unique_str = f"{content[:100]}{source}{time.time()}"
        return hashlib.md5(unique_str.encode()).hexdigest()

    def _index_entry(self, entry: "KnowledgeEntry"):
        """将条目索引到向量后端（若可用）"""
        if self._backend is not None:
            try:
                self._backend.add_document(entry.id, entry.content, entry.metadata)
            except Exception as exc:
                logger.warning(f"向量后端索引失败: {exc}")
    
    async def add_from_file(self, file_path: str, metadata: Dict[str, Any] = None) -> str:
        """从文件添加知识"""
        if not os.path.exists(file_path):
            raise ValueError(f"文件不存在: {file_path}")
        
        # 读取文件内容
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read()
        except Exception as e:
            raise ValueError(f"读取文件失败: {e}")
        
        # 创建知识条目
        entry_id = self._generate_id(content, file_path)
        entry = KnowledgeEntry(
            id=entry_id,
            content=content,
            source_type="file",
            source=file_path,
            metadata=metadata or {},
            timestamp=time.time()
        )
        
        self.knowledge_entries[entry_id] = entry
        self._index_entry(entry)
        self._save_knowledge()

        return entry_id

    async def add_from_url(self, url: str, metadata: Dict[str, Any] = None) -> str:
        """从 URL 添加知识"""
        # 抓取网页内容
        try:
            async with guarded_async_client(timeout=30.0) as client:
                response = await client.get(url)
                response.raise_for_status()
                content = response.text
        except Exception as e:
            raise ValueError(f"抓取网页失败: {e}")

        # 创建知识条目
        entry_id = self._generate_id(content, url)
        entry = KnowledgeEntry(
            id=entry_id,
            content=content,
            source_type="url",
            source=url,
            metadata=metadata or {},
            timestamp=time.time()
        )

        self.knowledge_entries[entry_id] = entry
        self._index_entry(entry)
        self._save_knowledge()

        return entry_id
    
    async def add_from_github(self, repo_url: str, metadata: Dict[str, Any] = None) -> str:
        """从 GitHub 仓库添加知识"""
        # 克隆仓库到临时目录
        repo_name = repo_url.split('/')[-1].replace('.git', '')
        clone_dir = os.path.join(self.persist_dir, "github_repos", repo_name)
        
        if not os.path.exists(clone_dir):
            try:
                # git clone(超时最长 300s)是同步阻塞调用,在 async 方法里直接跑会冻结
                # 整个节点事件循环达 5 分钟。卸载到线程。
                result = await asyncio.to_thread(
                    subprocess.run,
                    ['git', 'clone', '--depth', '1', repo_url, clone_dir],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if result.returncode != 0:
                    raise ValueError(f"克隆仓库失败: {result.stderr}")
            except Exception as e:
                raise ValueError(f"克隆仓库失败: {e}")
        
        # 遍历代码文件
        code_files = []
        for root, dirs, files in os.walk(clone_dir):
            # 跳过 .git 目录
            if '.git' in root:
                continue
            for file in files:
                if file.endswith(('.py', '.js', '.java', '.cpp', '.c', '.go', '.rs', '.md')):
                    file_path = os.path.join(root, file)
                    code_files.append(file_path)
        
        # 为每个代码文件创建知识条目
        entry_ids = []
        for file_path in code_files[:100]:  # 限制前 100 个文件
            try:
                with open(file_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                
                rel_path = os.path.relpath(file_path, clone_dir)
                entry_id = self._generate_id(content, f"{repo_url}/{rel_path}")
                entry = KnowledgeEntry(
                    id=entry_id,
                    content=content,
                    source_type="github",
                    source=f"{repo_url}/{rel_path}",
                    metadata={**(metadata or {}), "repo": repo_url, "file": rel_path},
                    timestamp=time.time()
                )
                
                self.knowledge_entries[entry_id] = entry
                entry_ids.append(entry_id)
            except Exception as e:
                print(f"⚠️ 读取文件失败 {file_path}: {e}")
        
        self._save_knowledge()
        
        return f"已添加 {len(entry_ids)} 个代码文件"
    
    async def add_from_memos(self, memos_url: str, tag: str = None, metadata: Dict[str, Any] = None) -> str:
        """从 Memos 添加知识"""
        # 调用 Memos API 获取笔记
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                # 假设 Memos API 端点
                api_url = f"{memos_url}/api/v1/memos"
                if tag:
                    api_url += f"?tag={tag}"
                
                response = await client.get(api_url)
                response.raise_for_status()
                memos = response.json()
        except Exception as e:
            raise ValueError(f"获取 Memos 失败: {e}")
        
        # 为每个笔记创建知识条目
        entry_ids = []
        for memo in memos:
            content = memo.get('content', '')
            memo_id = memo.get('id', '')
            
            entry_id = self._generate_id(content, f"{memos_url}/memo/{memo_id}")
            entry = KnowledgeEntry(
                id=entry_id,
                content=content,
                source_type="memos",
                source=f"{memos_url}/memo/{memo_id}",
                metadata={**(metadata or {}), "memo_id": memo_id},
                timestamp=time.time()
            )
            
            self.knowledge_entries[entry_id] = entry
            entry_ids.append(entry_id)
        
        self._save_knowledge()
        
        return f"已添加 {len(entry_ids)} 条 Memos 笔记"
    
    def search_keyword(self, query: str, top_k: int = 5) -> List[KnowledgeEntry]:
        """关键词搜索"""
        query_lower = query.lower()
        results = [e for e in self.knowledge_entries.values() if query_lower in e.content.lower()]
        results.sort(key=lambda x: x.timestamp, reverse=True)
        return results[:top_k]

    def search_vector(self, query: str, top_k: int = 5) -> List[KnowledgeEntry]:
        """向量搜索（优先使用统一向量后端，降级为关键词搜索）"""
        if self._backend is not None:
            try:
                backend_results = self._backend.search(query, top_k)
                entries = []
                for r in backend_results:
                    if r.doc_id in self.knowledge_entries:
                        entries.append(self.knowledge_entries[r.doc_id])
                    else:
                        entries.append(KnowledgeEntry(
                            id=r.doc_id,
                            content=r.content,
                            source_type="unknown",
                            source="",
                            metadata=r.metadata,
                        ))
                if entries:
                    return entries
            except Exception as exc:
                logger.warning(f"向量搜索失败: {exc}，降级为关键词搜索")
        return self.search_keyword(query, top_k)

    def search_hybrid(self, query: str, top_k: int = 5) -> List[KnowledgeEntry]:
        """混合搜索（关键词 + 向量，去重合并）"""
        keyword_results = self.search_keyword(query, top_k)
        vector_results = self.search_vector(query, top_k)

        seen_ids: set = set()
        results = []
        for entry in keyword_results + vector_results:
            if entry.id not in seen_ids:
                results.append(entry)
                seen_ids.add(entry.id)
        return results[:top_k]

    def ingest_knowledge(
        self,
        content: str,
        source: str = "direct",
        source_type: str = "text",
        tags: List[str] = None,
        metadata: Dict[str, Any] = None,
    ) -> str:
        """
        Knowledge Core 统一写入接口 — 供 RAGMemory 等上层组件直接调用

        本方法是 Node_105 对 RAGMemory/OpenClawd 侧的规范化写入入口。
        上层组件应通过 RAGMemory.ingest_knowledge() 调用此方法，
        而不直接操作 KnowledgeEntry 或 knowledge_entries 字典。

        Args:
            content:     知识正文
            source:      来源标识（如 "autonomous_learning"、文件路径、URL）
            source_type: 来源类型（"text"、"file"、"url"、"memos"、"experience"）
            tags:        语义标签列表（写入 metadata["tags"]）
            metadata:    扩展元数据

        Returns:
            写入成功的条目 ID
        """
        tags = tags or []
        meta = dict(metadata or {})
        if tags:
            meta["tags"] = tags

        entry_id = self._generate_id(content, source)
        entry = KnowledgeEntry(
            id=entry_id,
            content=content,
            source_type=source_type,
            source=source,
            metadata=meta,
            timestamp=time.time(),
        )
        self.knowledge_entries[entry_id] = entry
        self._index_entry(entry)
        self._save_knowledge()
        logger.info(f"Knowledge ingested: {entry_id} (source={source}, type={source_type})")
        return entry_id
    
    def ask(self, question: str, top_k: int = 3) -> Dict[str, Any]:
        """RAG 问答"""
        # 检索相关知识
        relevant_entries = self.search_hybrid(question, top_k)
        
        if not relevant_entries:
            return {
                "answer": "抱歉，我在知识库中没有找到相关信息。",
                "sources": []
            }
        
        # 构建上下文
        context = "\n\n".join([
            f"来源: {entry.source}\n内容: {entry.content[:500]}..."
            for entry in relevant_entries
        ])
        
        # Mock 模式：返回简单答案
        if self.use_mock:
            answer = f"根据知识库中的 {len(relevant_entries)} 条相关信息，我找到了以下内容：\n\n{context}"
        else:
            # 真实模式：调用 LLM 生成答案（通过 Node_50 或 Gemini）
            try:
                # 尝试调用 Gemini API
                import os
                gemini_key = os.getenv("GEMINI_API_KEY")
                if gemini_key:
                    from google import genai
                    client = genai.Client(api_key=gemini_key)
                    prompt = f"问题：{question}\n\n相关知识：\n{context}\n\n请根据上述知识回答问题。"
                    response = client.models.generate_content(
                        model=default_model("google"),
                        contents=prompt
                    )
                    answer = response.text
                else:
                    answer = f"根据知识库中的 {len(relevant_entries)} 条相关信息：\n\n{context}\n\n（未配置 LLM，无法生成智能答案）"
            except Exception as e:
                logger.debug("Fallback triggered: %s", e)
                answer = f"根据知识库中的 {len(relevant_entries)} 条相关信息：\n\n{context}\n\n（LLM 调用失败: {str(e)}）"
        
        return {
            "answer": answer,
            "sources": [entry.source for entry in relevant_entries]
        }

# ============================================================================
# 全局实例
# ============================================================================

kb = UnifiedKnowledgeBase()

# ============================================================================
# API 端点
# ============================================================================

@app.get("/health")
async def health():
    """健康检查"""
    return {
        "status": "healthy",
        "node_id": "105",
        "name": "Unified Knowledge Base",
        "knowledge_count": len(kb.knowledge_entries),
        "mock_mode": kb.use_mock
    }

@app.post("/add")
async def add_knowledge(request: AddKnowledgeRequest, background_tasks: BackgroundTasks):
    """添加知识"""
    try:
        if request.source_type == "file":
            entry_id = await kb.add_from_file(request.source, request.metadata)
            return {"success": True, "entry_id": entry_id}
        
        elif request.source_type == "url":
            entry_id = await kb.add_from_url(request.source, request.metadata)
            return {"success": True, "entry_id": entry_id}
        
        elif request.source_type == "github":
            # GitHub 仓库较大，放到后台任务
            background_tasks.add_task(kb.add_from_github, request.source, request.metadata)
            return {"success": True, "message": "GitHub 仓库正在后台处理"}
        
        elif request.source_type == "memos":
            entry_id = await kb.add_from_memos(request.source, metadata=request.metadata)
            return {"success": True, "message": entry_id}
        
        elif request.source_type == "text":
            # 直接添加文本
            if not request.content:
                raise HTTPException(status_code=400, detail="content 不能为空")
            
            entry_id = kb._generate_id(request.content, "text")
            entry = KnowledgeEntry(
                id=entry_id,
                content=request.content,
                source_type="text",
                source="direct_input",
                metadata=request.metadata or {},
                timestamp=time.time()
            )
            kb.knowledge_entries[entry_id] = entry
            kb._save_knowledge()
            
            return {"success": True, "entry_id": entry_id}
        
        else:
            raise HTTPException(status_code=400, detail=f"不支持的 source_type: {request.source_type}")
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/search")
async def search(request: SearchRequest):
    """搜索知识"""
    try:
        if request.search_type == "keyword":
            results = kb.search_keyword(request.query, request.top_k)
        elif request.search_type == "vector":
            results = kb.search_vector(request.query, request.top_k)
        elif request.search_type == "hybrid":
            results = kb.search_hybrid(request.query, request.top_k)
        else:
            raise HTTPException(status_code=400, detail=f"不支持的 search_type: {request.search_type}")
        
        return {
            "success": True,
            "count": len(results),
            "results": [
                {
                    "id": entry.id,
                    "content": entry.content[:200] + "..." if len(entry.content) > 200 else entry.content,
                    "source_type": entry.source_type,
                    "source": entry.source,
                    "metadata": entry.metadata,
                    "timestamp": entry.timestamp
                }
                for entry in results
            ]
        }
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/ask")
async def ask(request: AskRequest):
    """RAG 问答"""
    try:
        result = kb.ask(request.question, request.top_k)
        return {"success": True, **result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/stats")
async def stats():
    """统计信息"""
    source_types = {}
    for entry in kb.knowledge_entries.values():
        source_types[entry.source_type] = source_types.get(entry.source_type, 0) + 1
    
    return {
        "total_entries": len(kb.knowledge_entries),
        "source_types": source_types,
        "persist_dir": kb.persist_dir,
        "mock_mode": kb.use_mock
    }

@app.delete("/clear")
async def clear():
    """清空知识库"""
    # 同时从向量后端删除每个文档,否则 knowledge_entries 清空了但向量库仍保留全部
    # 文档(无界增长,且 search_vector 会返回已删条目的孤儿命中)。后端只有
    # delete_document,故先按 id 逐个删除,再清 dict。
    backend = getattr(kb, "_backend", None)
    if backend is not None:
        for _doc_id in list(kb.knowledge_entries.keys()):
            try:
                backend.delete_document(_doc_id)
            except Exception as exc:
                logger.warning(f"向量后端删除失败 {_doc_id}: {exc}")
    kb.knowledge_entries.clear()
    kb._save_knowledge()
    return {"success": True, "message": "知识库已清空"}

# ============================================================================
# 启动服务
# ============================================================================



class MCPCallRequest(BaseModel):
    tool: str
    params: dict = {}

@app.post("/mcp/call")
async def mcp_call(request: MCPCallRequest):
    """MCP tool call dispatcher"""
    if request.tool == "health":
        return {"success": True, "tool": request.tool, "result": {"status": "healthy", "node": "Node_105_UnifiedKnowledgeBase"}}
    raise HTTPException(status_code=404, detail=f"Unknown tool: {request.tool}")


@app.get("/status")
async def get_status():
    """节点状态"""
    return {
        "node": "Node_105_UnifiedKnowledgeBase",
        "status": "running",
        "version": "1.0.0",
        "port": 8105,
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8105)
