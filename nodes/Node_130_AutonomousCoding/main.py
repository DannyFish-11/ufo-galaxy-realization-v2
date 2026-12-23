"""
Node 130: AutonomousCoding — 自主编程引擎
==========================================
提供代码生成、Bug 修复、测试编写、优化、重构、质量分析功能。
底层委托到 enhancements/coding/autonomous_coding_engine_v2.py。
"""

import json
import asyncio
import logging
from typing import Any, Dict

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from nodes.common.cors_config import get_cors_origins

logger = logging.getLogger("Node_130_AutonomousCoding")

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 130 - AutonomousCoding", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_130_AutonomousCoding")

# 和智能体直接调这个节点走同一个入口
from nodes.Node_130_AutonomousCoding import fusion_entry


class CodingRequest(BaseModel):
    action: str = Field(..., description="操作: generate_code/fix_bug/write_tests/optimize/refactor/document")
    code: str = Field(default="", description="源代码（部分操作必填）")
    language: str = Field(default="python", description="编程语言")
    description: str = Field(default="", description="任务描述")
    params: Dict[str, Any] = Field(default_factory=dict, description="额外参数")


@app.get("/health")
async def health():
    return {"status": "ok", "node": "Node_130_AutonomousCoding"}


@app.get("/status")
async def status():
    return {
        "node": "Node_130_AutonomousCoding",
        "status": "running",
        "actions": ["generate_code", "fix_bug", "write_tests", "optimize", "refactor", "document"],
    }


@app.post("/execute")
async def execute(req: CodingRequest):
    """执行编程任务"""
    what = f"{req.description}\n\n```{req.language}\n{req.code}\n```" if req.code else req.description
    params = {**req.params, "description": what, "language": req.language}
    result = await asyncio.to_thread(fusion_entry.execute, req.action, params)
    return {"action": req.action, **result}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8130)
