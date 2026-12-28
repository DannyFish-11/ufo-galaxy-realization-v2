"""
Node 22: BraveSearch - Brave搜索节点
======================================
网页、新闻、图片、视频搜索:走全系统共用的 ``core/web_search.py`` —— 配了 Brave 密钥用 Brave,
没配走不用密钥的公开搜索引擎。搜索联想词(suggest)只有 Brave 有。
"""
import asyncio
import os
import requests
from datetime import datetime
from typing import Dict, Any, List, Optional
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from core.web_search import SearchFailed, search as web_search
from nodes.common.cors_config import get_cors_origins

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 22 - BraveSearch", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=get_cors_origins(), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_22_BraveSearch")

# Brave配置
BRAVE_API_KEY = os.getenv("BRAVE_API_KEY", "")
BRAVE_API_URL = "https://api.search.brave.com/res/v1"

class SearchRequest(BaseModel):
    query: str
    count: int = 10
    offset: int = 0
    search_type: str = "web"  # web, news, images, videos

class BraveSearchManager:
    def __init__(self):
        self.api_key = BRAVE_API_KEY
        self.api_url = BRAVE_API_URL

    def suggest(self, query: str) -> List[str]:
        """搜索建议"""
        if not self.api_key:
            raise RuntimeError("Brave API key not configured")

        headers = {"X-Subscription-Token": self.api_key}
        params = {"q": query}

        response = requests.get(
            f"{self.api_url}/suggest",
            headers=headers,
            params=params,
            timeout=5
        )

        if response.status_code == 200:
            data = response.json()
            return [s.get("query") for s in data.get("results", [])]
        return []

# 全局Brave搜索管理器
brave_manager = BraveSearchManager()

# ============ API 端点 ============

@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "node_id": "22",
        "name": "BraveSearch",
        "api_configured": True,
        "brave_key": bool(BRAVE_API_KEY),
        "timestamp": datetime.now().isoformat()
    }

@app.get("/status")
async def node_status():
    """Node status endpoint."""
    return {
        "node_id": "22",
        "name": "BraveSearch",
        "port": 8022,
        "configured": True,
        "brave_key": bool(BRAVE_API_KEY),
        "timestamp": datetime.now().isoformat()
    }

@app.post("/search")
async def search(request: SearchRequest):
    """执行搜索"""
    try:
        rows = await asyncio.to_thread(
            web_search, request.query, request.count, request.search_type, request.offset
        )
        return {"query": request.query, "results": rows}
    except SearchFailed as e:
        raise HTTPException(status_code=502, detail=str(e))

@app.get("/suggest")
async def suggest(query: str):
    """搜索建议"""
    try:
        suggestions = brave_manager.suggest(query)
        return {"suggestions": suggestions}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

def actions() -> Dict[str, Any]:
    """统一入口 :func:`execute` 认的动作(模型的节点目录 nodes__list 照这个列)。"""
    from nodes.common.service_entry import param

    return {
        "search": {
            "summary": "联网搜索(不用密钥;配了 Brave 密钥就先用它),回标题、链接、摘要",
            "params": [
                param("query", required=True),
                param("count", "int", note="条数,默认 10"),
                param("offset", "int"),
                param("search_type", note="web(默认)/ news / images / videos"),
            ],
        },
        "suggest": {"summary": "搜索联想词(要 BRAVE_API_KEY)", "params": [param("query", required=True)]},
    }


async def execute(command: str, **params: Any) -> Dict[str, Any]:
    """统一执行器的入口(``fusion_entry.py`` 在模块上按 process / execute / run / handle 找)。搜不到照实失败。"""
    if command not in ("search", "suggest"):
        return {"success": False, "error": f"Unknown action: {command}(支持 search / suggest)"}
    query = str(params.get("query") or params.get("q") or "").strip()
    if not query:
        return {"success": False, "error": "缺 query"}
    if command == "search":
        try:
            rows = await asyncio.to_thread(
                web_search,
                query,
                int(params.get("count") or 10),
                str(params.get("search_type") or "web"),
                int(params.get("offset") or 0),
            )
        except SearchFailed as exc:
            return {"success": False, "error": str(exc)}
        return {"success": True, "query": query, "results": rows}
    brave_manager.api_key = os.getenv("BRAVE_API_KEY", "") or brave_manager.api_key  # 面板后配的 Key 也认
    if not brave_manager.api_key:
        return {"success": False, "error": "没配 BRAVE_API_KEY,联想词用不了"}
    try:
        return {"success": True, "suggestions": await asyncio.to_thread(brave_manager.suggest, query)}
    except Exception as exc:  # noqa: BLE001 — 网络 / 配额 / 返回不对,照实说
        return {"success": False, "error": f"Brave 联想词失败:{exc}"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8022)
