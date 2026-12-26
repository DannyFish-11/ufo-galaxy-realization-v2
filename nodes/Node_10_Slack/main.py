"""
Node 10: Slack - Slack 集成服务节点
=====================================
提供消息发送、频道管理、用户查询、表情反应等功能
"""

import logging  # auto: ensure module logger is defined
logger = logging.getLogger(__name__)

import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from core.oauth_connectors import token_for
from nodes.common.cors_config import get_cors_origins


# 配置
PORT = 8010
SLACK_DEFAULT_CHANNEL = os.getenv("SLACK_DEFAULT_CHANNEL", "#general")

# 统计
stats: Dict[str, int] = {"messages_sent": 0, "api_calls": 0, "error_count": 0}

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 10 - Slack", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_10_Slack")


# ─── 工具函数 ─────────────────────────────────────────────────────────────────

class SlackApiError(Exception):
    """Slack 说没做成(HTTP 是 200,回答里 ``ok: false``)。"""


class SlackClient:
    """Slack Web API。原先用 slack-sdk,可它不在依赖清单里:新装的机器上这个节点一个动作都做不了。"""

    def __init__(self, token: str):
        self._token = token

    async def call(self, method: str, **params: Any) -> Dict[str, Any]:
        body = {k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in params.items()}
        async with httpx.AsyncClient(timeout=30.0) as client:
            answer = await client.post(
                f"https://slack.com/api/{method}", data=body, headers={"Authorization": f"Bearer {self._token}"}
            )
        said = answer.json()
        if not said.get("ok"):
            raise SlackApiError(said.get("error") or f"HTTP {answer.status_code}")
        return said


def _require_slack() -> SlackClient:
    """已连接的 Slack 客户端;没连接就照实说。"""
    token = token_for("slack")
    if not token:
        raise HTTPException(
            status_code=503,
            detail={"error": "Slack 还没连接(也没有 SLACK_BOT_TOKEN)", "success": False},
        )
    return SlackClient(token)


# ─── 请求模型 ────────────────────────────────────────────────────────────────

class SendMessageRequest(BaseModel):
    channel: str = SLACK_DEFAULT_CHANNEL
    text: str
    blocks: Optional[List[Dict[str, Any]]] = None


class CreateChannelRequest(BaseModel):
    name: str
    is_private: bool = False


class UserInfoRequest(BaseModel):
    user_id: str


class AddReactionRequest(BaseModel):
    channel: str
    timestamp: str
    name: str


# ─── 端点 ─────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "node_id": "10",
        "name": "Slack",
        "port": PORT,
        "slack_configured": bool(token_for("slack")),
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/status")
async def status():
    return {
        "node": "Slack",
        "port": PORT,
        "config": {
            "token_set": bool(token_for("slack")),
            "default_channel": SLACK_DEFAULT_CHANNEL,
        },
        "stats": stats,
        "timestamp": datetime.now().isoformat(),
    }


@app.post("/messages/send")
async def send_message(request: SendMessageRequest):
    """向指定频道发送消息。"""
    client = _require_slack()
    stats["api_calls"] += 1
    try:
        kwargs: Dict[str, Any] = {"channel": request.channel, "text": request.text}
        if request.blocks:
            kwargs["blocks"] = request.blocks
        response = await client.call("chat.postMessage", **kwargs)
        stats["messages_sent"] += 1
        return {"success": True, "ts": response["ts"], "channel": response["channel"]}
    except SlackApiError as exc:
        stats["error_count"] += 1
        raise HTTPException(status_code=400, detail={"error": str(exc), "success": False})
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        stats["error_count"] += 1
        raise HTTPException(status_code=500, detail={"error": str(exc), "success": False})


@app.get("/messages/history")
async def get_history(
    channel: str = Query(..., description="频道 ID 或名称"),
    limit: int = Query(100, ge=1, le=1000),
):
    """获取频道消息历史。"""
    client = _require_slack()
    stats["api_calls"] += 1
    try:
        response = await client.call("conversations.history", channel=channel, limit=limit)
        return {
            "success": True,
            "channel": channel,
            "messages": response.get("messages", []),
            "has_more": response.get("has_more", False),
        }
    except SlackApiError as exc:
        stats["error_count"] += 1
        raise HTTPException(status_code=400, detail={"error": str(exc), "success": False})
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        stats["error_count"] += 1
        raise HTTPException(status_code=500, detail={"error": str(exc), "success": False})


@app.post("/channels/create")
async def create_channel(request: CreateChannelRequest):
    """创建新频道。"""
    client = _require_slack()
    stats["api_calls"] += 1
    try:
        response = await client.call("conversations.create", name=request.name, is_private=request.is_private)
        channel = response.get("channel", {})
        return {"success": True, "channel_id": channel.get("id"), "name": channel.get("name")}
    except SlackApiError as exc:
        stats["error_count"] += 1
        raise HTTPException(status_code=400, detail={"error": str(exc), "success": False})
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        stats["error_count"] += 1
        raise HTTPException(status_code=500, detail={"error": str(exc), "success": False})


@app.get("/channels/list")
async def list_channels():
    """列出所有公开频道。"""
    client = _require_slack()
    stats["api_calls"] += 1
    try:
        response = await client.call("conversations.list")
        channels = [
            {"id": c.get("id"), "name": c.get("name"), "is_private": c.get("is_private", False)}
            for c in response.get("channels", [])
        ]
        return {"success": True, "channels": channels, "total": len(channels)}
    except SlackApiError as exc:
        stats["error_count"] += 1
        raise HTTPException(status_code=400, detail={"error": str(exc), "success": False})
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        stats["error_count"] += 1
        raise HTTPException(status_code=500, detail={"error": str(exc), "success": False})


@app.post("/users/info")
async def get_user_info(request: UserInfoRequest):
    """获取用户信息。"""
    client = _require_slack()
    stats["api_calls"] += 1
    try:
        response = await client.call("users.info", user=request.user_id)
        user = response.get("user", {})
        return {"success": True, "user": user}
    except SlackApiError as exc:
        stats["error_count"] += 1
        raise HTTPException(status_code=400, detail={"error": str(exc), "success": False})
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        stats["error_count"] += 1
        raise HTTPException(status_code=500, detail={"error": str(exc), "success": False})


@app.post("/reactions/add")
async def add_reaction(request: AddReactionRequest):
    """向消息添加表情反应。"""
    client = _require_slack()
    stats["api_calls"] += 1
    try:
        await client.call(
            "reactions.add",
            channel=request.channel,
            timestamp=request.timestamp,
            name=request.name,
        )
        return {"success": True, "channel": request.channel, "timestamp": request.timestamp, "reaction": request.name}
    except SlackApiError as exc:
        stats["error_count"] += 1
        raise HTTPException(status_code=400, detail={"error": str(exc), "success": False})
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        stats["error_count"] += 1
        raise HTTPException(status_code=500, detail={"error": str(exc), "success": False})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
