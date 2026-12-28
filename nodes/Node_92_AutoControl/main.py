"""
Node 92: AutoControl - 统一自动操控接口

功能：
1. 统一的操控接口（Windows + Android）
2. 支持点击、输入、滚动、按键等操作
3. 支持远程设备操控
4. 自动路由到对应的平台

版本：1.0.0
日期：2026-01-22
作者：Manus AI
"""

import logging  # auto: ensure module logger is defined

logger = logging.getLogger(__name__)


import asyncio
import os
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import quote

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from core.node_peer import peer_client
from nodes.common.action_gate import action_guard
from nodes.common.cors_config import get_cors_origins

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 92 - AutoControl", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)

# HTTP 面的身份认证。权限闸回答"这个动作允许吗",这一层回答"调用方是谁"——
# 此前这个节点两个问题都没有答案。实现在 nodes.common.node_auth,
# 判定复用 core.auth(网关与 launcher 早就在用的那一套)。
install_node_auth(app, "Node_92_AutoControl")

# HTTP 面的动作权限闸。判定在 core.node_action_permissions,接线在
# nodes.common.action_gate —— 此前这一面一道门都没有,manifest 只对
# 统一执行器那条路生效。
_require = action_guard("Node_92_AutoControl")

# ============================================================================
# 配置
# ============================================================================

# 节点地址
NODE_45_DESKTOP_URL = os.getenv("NODE_45_DESKTOP_URL", "http://localhost:8045")
NODE_33_ADB_URL = os.getenv("NODE_33_ADB_URL", "http://localhost:8033")

# ============================================================================
# 数据模型
# ============================================================================

class ClickRequest(BaseModel):
    """点击"""
    device_id: Optional[str] = None
    platform: str = "windows"
    x: int
    y: int
    clicks: int = 1
    button: str = "left"

class InputRequest(BaseModel):
    """输入"""
    device_id: Optional[str] = None
    platform: str = "windows"
    text: str

class ScrollRequest(BaseModel):
    """滚动"""
    device_id: Optional[str] = None
    platform: str = "windows"
    amount: int = 100
    direction: Optional[str] = None  # up, down, left, right

class PressKeyRequest(BaseModel):
    """按键"""
    device_id: Optional[str] = None
    platform: str = "windows"
    key: str

class HotkeyRequest(BaseModel):
    """组合键"""
    device_id: Optional[str] = None
    platform: str = "windows"
    keys: str  # e.g., "ctrl+c"

# ============================================================================
# 辅助函数
# ============================================================================

async def call_node(url: str, endpoint: str, data: dict) -> dict:
    """调用其他节点"""
    try:
        async with peer_client(timeout=30.0) as client:
            response = await client.post(f"{url}{endpoint}", json=data)
            response.raise_for_status()
            return response.json()
    except Exception as e:
        return {"success": False, "error": str(e)}

# ============================================================================
# Windows 操控
# ============================================================================

async def windows_click(x: int, y: int, clicks: int = 1, button: str = "left") -> Dict[str, Any]:
    """Windows 点击"""
    result = await call_node(NODE_45_DESKTOP_URL, "/click", {
        "x": x,
        "y": y,
        "clicks": clicks,
        "button": button
    })
    return result

async def windows_input(text: str) -> Dict[str, Any]:
    """Windows 输入"""
    result = await call_node(NODE_45_DESKTOP_URL, "/type", {
        "text": text,
        "interval": 0.05
    })
    return result

async def windows_scroll(amount: int) -> Dict[str, Any]:
    """Windows 滚动"""
    # 这里 amount > 0 是往下;pyautogui 正数是往上
    return await call_node(NODE_45_DESKTOP_URL, f"/scroll?amount={-amount}", {})

async def windows_press_key(key: str) -> Dict[str, Any]:
    """Windows 按键"""
    return await call_node(NODE_45_DESKTOP_URL, f"/press?key={quote(key, safe='')}", {})

async def windows_hotkey(keys: str) -> Dict[str, Any]:
    """Windows 组合键"""
    result = await call_node(NODE_45_DESKTOP_URL, "/hotkey", {
        "keys": keys
    })
    return result

# ============================================================================
# Android 操控
# ============================================================================

async def android_click(device_id: str, x: int, y: int) -> Dict[str, Any]:
    """Android 点击（通过 Node_33 ADB）"""
    result = await call_node(NODE_33_ADB_URL, "/tap", {
        "device_id": device_id,
        "x": x,
        "y": y
    })
    return result

async def android_input(device_id: str, text: str) -> Dict[str, Any]:
    """Android 输入（通过 Node_33 ADB）"""
    result = await call_node(NODE_33_ADB_URL, "/input", {"device_id": device_id, "text": text})
    return result


#: 往哪边滚 → 手指从哪滑到哪(落在常见手机屏幕中间,横竖都在屏内)
_SWIPES = {
    "down": (500, 1400, 500, 600),
    "up": (500, 600, 500, 1400),
    "right": (900, 1000, 200, 1000),
    "left": (200, 1000, 900, 1000),
}


async def android_scroll(device_id: str, direction: str) -> Dict[str, Any]:
    """Android 滚动（通过 Node_33 ADB）"""
    if direction not in _SWIPES:
        return {"success": False, "error": f"不认识的方向 {direction},可以是 {'、'.join(_SWIPES)}"}
    x1, y1, x2, y2 = _SWIPES[direction]
    return await call_node(NODE_33_ADB_URL, "/swipe", {"device_id": device_id, "x1": x1, "y1": y1, "x2": x2, "y2": y2})

async def android_press_key(device_id: str, key: str) -> Dict[str, Any]:
    """Android 按键（通过 Node_33 ADB）"""
    result = await call_node(NODE_33_ADB_URL, "/keyevent", {"device_id": device_id, "keycode": key})
    return result

# ============================================================================
# API 端点
# ============================================================================

@app.post("/click")
async def click(request: ClickRequest) -> Dict[str, Any]:
    """点击"""
    _require("click")
    if request.platform == "windows":
        return await windows_click(request.x, request.y, request.clicks, request.button)
    elif request.platform == "android":
        if not request.device_id:
            return {"success": False, "error": "device_id required for Android"}
        return await android_click(request.device_id, request.x, request.y)
    else:
        return {"success": False, "error": f"Unsupported platform: {request.platform}"}

@app.post("/input")
async def input_text(request: InputRequest) -> Dict[str, Any]:
    """输入"""
    _require("input")
    if request.platform == "windows":
        return await windows_input(request.text)
    elif request.platform == "android":
        if not request.device_id:
            return {"success": False, "error": "device_id required for Android"}
        return await android_input(request.device_id, request.text)
    else:
        return {"success": False, "error": f"Unsupported platform: {request.platform}"}

@app.post("/scroll")
async def scroll(request: ScrollRequest) -> Dict[str, Any]:
    """滚动"""
    _require("scroll")
    if request.platform == "windows":
        return await windows_scroll(request.amount)
    elif request.platform == "android":
        if not request.device_id:
            return {"success": False, "error": "device_id required for Android"}
        direction = request.direction or ("down" if request.amount > 0 else "up")
        return await android_scroll(request.device_id, direction)
    else:
        return {"success": False, "error": f"Unsupported platform: {request.platform}"}

@app.post("/press_key")
async def press_key(request: PressKeyRequest) -> Dict[str, Any]:
    """按键"""
    _require("press_key")
    if request.platform == "windows":
        return await windows_press_key(request.key)
    elif request.platform == "android":
        if not request.device_id:
            return {"success": False, "error": "device_id required for Android"}
        return await android_press_key(request.device_id, request.key)
    else:
        return {"success": False, "error": f"Unsupported platform: {request.platform}"}

@app.post("/hotkey")
async def hotkey(request: HotkeyRequest) -> Dict[str, Any]:
    """组合键"""
    _require("hotkey")
    if request.platform == "windows":
        return await windows_hotkey(request.keys)
    elif request.platform == "android":
        # Android 不支持组合键
        return {"success": False, "error": "Hotkey not supported on Android"}
    else:
        return {"success": False, "error": f"Unsupported platform: {request.platform}"}

# ============================================================================
# 健康检查
# ============================================================================

@app.get("/health")
async def health():
    """健康检查"""
    # 检查依赖节点
    node_45_status = "unknown"
    node_33_status = "unknown"
    
    try:
        async with peer_client(timeout=5.0) as client:
            response = await client.get(f"{NODE_45_DESKTOP_URL}/health")
            if response.status_code == 200:
                node_45_status = "healthy"
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        node_45_status = "unhealthy"
    
    try:
        async with peer_client(timeout=5.0) as client:
            response = await client.get(f"{NODE_33_ADB_URL}/health")
            if response.status_code == 200:
                node_33_status = "healthy"
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        node_33_status = "unhealthy"
    
    return {
        "status": "healthy",
        "node_id": "92",
        "name": "AutoControl",
        "version": "1.0.0",
        "dependencies": {
            "node_45_desktop": node_45_status,
            "node_33_adb": node_33_status
        },
        "supported_platforms": ["windows", "android"],
        "timestamp": datetime.now().isoformat()
    }

# ============================================================================
# MCP 调用接口
# ============================================================================

@app.post("/mcp/call")
async def mcp_call(request: dict) -> Dict[str, Any]:
    """MCP 调用接口"""
    _require(str((request or {}).get("tool") or ""))
    tool = request.get("tool", "")
    params = request.get("params", {})
    
    if tool == "click":
        return await click(ClickRequest(**params))
    elif tool == "input":
        return await input_text(InputRequest(**params))
    elif tool == "scroll":
        return await scroll(ScrollRequest(**params))
    elif tool == "press_key":
        return await press_key(PressKeyRequest(**params))
    elif tool == "hotkey":
        return await hotkey(HotkeyRequest(**params))
    else:
        raise HTTPException(status_code=400, detail=f"Unknown tool: {tool}")

# ============================================================================
# 启动服务
# ============================================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8092)
