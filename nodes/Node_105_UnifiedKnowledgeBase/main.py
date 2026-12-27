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
import logging
import asyncio
import httpx
from typing import Dict, Any, Optional
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import subprocess
from core.provider_registry import default_model
from nodes.common.cors_config import get_cors_origins
from core.document_text import read_document
from core.knowledge_store import KnowledgeEntry, KnowledgeStore  # noqa: F401 — KnowledgeEntry 由这里再导出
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

class UnifiedKnowledgeBase(KnowledgeStore):
    """知识库(Node 105)。存、查、去重都在 core/knowledge_store.py;这里只多几种要联网的来源和问答。"""

    @property
    def use_mock(self) -> bool:
        """没开向量库(默认就是全文检索)。"""
        return self._vectors is None

    async def add_from_file(self, file_path: str, metadata: Dict[str, Any] = None, title: str = "") -> Dict[str, Any]:
        """从文件添加知识"""
        if not os.path.isfile(file_path):
            raise ValueError(f"文件不存在: {file_path}")
        return await asyncio.to_thread(self.add_file, file_path, metadata, title)

    async def add_from_url(self, url: str, metadata: Dict[str, Any] = None, title: str = "") -> Dict[str, Any]:
        """从网址添加知识(网页或网上的 PDF / Word);存的是正文,不是网页源码"""
        try:
            async with guarded_async_client(
                timeout=60.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (compatible; Galaxy)"}
            ) as client:
                response = await client.get(url)
                response.raise_for_status()
        except Exception as e:
            raise ValueError(f"抓取网页失败: {e}")

        def _store() -> Dict[str, Any]:
            found, text = read_document(response.content, url, response.headers.get("content-type", ""))
            return self.add_document(text, url, "url", title=title or found or url, metadata=metadata)

        return await asyncio.to_thread(_store)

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
                source = f"{repo_url}/{rel_path}"
                added = self.add_document(
                    content, source, "github", title=rel_path, metadata={**(metadata or {}), "repo": repo_url}
                )
                entry_ids.append(added["id"])
            except Exception as e:
                print(f"⚠️ 读取文件失败 {file_path}: {e}")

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
            
            if content:
                source = f"{memos_url}/memo/{memo_id}"
                entry_ids.append(self.ingest_knowledge(content, source, "memos", metadata=metadata))

        return f"已添加 {len(entry_ids)} 条 Memos 笔记"
    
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
            added = await kb.add_from_file(request.source, request.metadata)
            return {"success": True, "entry_id": added["id"], **added}
        
        elif request.source_type == "url":
            added = await kb.add_from_url(request.source, request.metadata)
            return {"success": True, "entry_id": added["id"], **added}
        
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
            
            title = str((request.metadata or {}).get("title") or "") or request.content.strip()[:30]
            source = request.source or "direct_input"
            added = kb.add_document(request.content, source, "text", title=title, metadata=request.metadata)
            return {"success": True, "entry_id": added["id"], **added}

        else:
            raise HTTPException(status_code=400, detail=f"不支持的 source_type: {request.source_type}")

    except HTTPException:
        raise
    except ValueError as e:  # 文件不存在、读不出文字、网页打不开:话是说给人听的
        raise HTTPException(status_code=422, detail=str(e))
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
    kb.clear()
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
