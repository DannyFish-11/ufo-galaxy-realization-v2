"""
Node 27: SmartHome - 智能家居控制服务节点
==========================================
通过 Home Assistant REST API 及内存设备注册表提供智能家居控制功能。
支持 Home Assistant 直连（长尾厂商如 Tuya 经 HA 集成桥接），并提供本地
in-memory 设备回退。
"""

import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from nodes.common.cors_config import get_cors_origins

try:
    import httpx

    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False

logger = logging.getLogger(__name__)

PORT = 8027

HA_URL = os.getenv("HOME_ASSISTANT_URL", "").rstrip("/")
HA_TOKEN = os.getenv("HOME_ASSISTANT_TOKEN", "")
# Tuya 假接入已删除:此前只读 env 就在 /status 汇报 "tuya_configured",
# 代码里没有任何 Tuya SDK/HTTP 调用——纯假信号。长尾厂商设备一律经
# Home Assistant 桥接(HA 有成熟的 Tuya 集成),不在本节点重复造轮子。

# In-memory device registry and scene store (fallback / standalone mode).
# _devices: {device_id: {device_id, name, type, protocol, ip_address, state, online, registered_at}}
# _scenes:  {scene_id: {scene_id, ...}} — populated externally or via HA.
# Note: contents are lost on process restart.
_devices: Dict[str, Dict[str, Any]] = {}
_scenes: Dict[str, Dict[str, Any]] = {}

stats: Dict[str, int] = {"commands_sent": 0, "ha_calls": 0, "error_count": 0}

from nodes.common.action_gate import action_guard

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 27 - SmartHome", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# HTTP 面的身份认证。权限闸回答"这个动作允许吗",这一层回答"调用方是谁"——
# 此前这个节点两个问题都没有答案。实现在 nodes.common.node_auth,
# 判定复用 core.auth(网关与 launcher 早就在用的那一套)。
install_node_auth(app, "Node_27_SmartHome")

# HTTP 面的动作权限闸。判定在 core.node_action_permissions,接线在
# nodes.common.action_gate —— 此前这一面一道门都没有,manifest 只对
# 统一执行器那条路生效。
_require = action_guard("Node_27_SmartHome")


# ─── 工具函数 ─────────────────────────────────────────────────────────────────


def _ha_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {HA_TOKEN}",
        "Content-Type": "application/json",
    }


def _require_ha():
    if not HA_URL or not HA_TOKEN:
        raise HTTPException(
            status_code=503,
            detail={"error": "HOME_ASSISTANT_URL or HOME_ASSISTANT_TOKEN not configured", "success": False},
        )
    if not HTTPX_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail={"error": "httpx not installed. Run: pip install httpx", "success": False},
        )


async def _ha_get(path: str) -> Any:
    _require_ha()
    stats["ha_calls"] += 1
    async with httpx.AsyncClient() as client:
        response = await client.get(f"{HA_URL}/api{path}", headers=_ha_headers(), timeout=15.0)
    if response.status_code >= 400:
        stats["error_count"] += 1
        raise HTTPException(
            status_code=response.status_code,
            detail={"error": f"Home Assistant error: {response.text}", "success": False},
        )
    return response.json()


async def _ha_post(path: str, payload: Dict[str, Any]) -> Any:
    _require_ha()
    stats["ha_calls"] += 1
    async with httpx.AsyncClient() as client:
        response = await client.post(f"{HA_URL}/api{path}", headers=_ha_headers(), json=payload, timeout=15.0)
    if response.status_code >= 400:
        stats["error_count"] += 1
        raise HTTPException(
            status_code=response.status_code,
            detail={"error": f"Home Assistant error: {response.text}", "success": False},
        )
    return response.json()


# ─── 请求模型 ────────────────────────────────────────────────────────────────


class RegisterDeviceRequest(BaseModel):
    device_id: str
    name: str
    type: str
    protocol: str
    ip_address: Optional[str] = None


class ControlDeviceRequest(BaseModel):
    device_id: str
    action: str
    params: Dict[str, Any] = {}


class TriggerSceneRequest(BaseModel):
    scene_id: str


class HACallRequest(BaseModel):
    domain: str
    service: str
    entity_id: Optional[str] = None
    data: Dict[str, Any] = {}


# ─── 端点 ─────────────────────────────────────────────────────────────────────


@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "node_id": "27",
        "name": "SmartHome",
        "port": PORT,
        "ha_configured": bool(HA_URL and HA_TOKEN),
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/status")
async def status():
    integrations: List[str] = []
    if HA_URL and HA_TOKEN:
        integrations.append("home_assistant")
    if not integrations:
        integrations.append("in_memory_mock")

    return {
        "node_id": "27",
        "name": "SmartHome",
        "configured": bool(HA_URL and HA_TOKEN),
        "config_summary": {
            "ha_url": HA_URL or None,
            "ha_token_set": bool(HA_TOKEN),
        },
        "device_count": len(_devices),
        "scene_count": len(_scenes),
        "integrations_available": integrations,
        "stats": stats,
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/devices")
async def list_devices():
    """列出所有已知设备。"""
    _require("list_devices")
    return {
        "success": True,
        "devices": list(_devices.values()),
        "count": len(_devices),
    }


@app.post("/devices/register")
async def register_device(request: RegisterDeviceRequest):
    """注册新设备到内存注册表。"""
    _require("register_device")
    device = {
        "device_id": request.device_id,
        "name": request.name,
        "type": request.type,
        "protocol": request.protocol,
        "ip_address": request.ip_address,
        "state": {},
        "online": True,
        "registered_at": datetime.now().isoformat(),
    }
    _devices[request.device_id] = device
    return {"success": True, "device": device}


@app.get("/devices/{device_id}")
async def get_device(device_id: str):
    """获取指定设备的详细信息。"""
    _require("get_device")
    device = _devices.get(device_id)
    if not device:
        raise HTTPException(
            status_code=404,
            detail={"error": f"Device '{device_id}' not found", "success": False},
        )
    return {"success": True, "device": device}


@app.post("/devices/control")
async def control_device(request: ControlDeviceRequest):
    """控制设备（on/off/set_brightness 等）。如果配置了 HA，优先转发。"""
    _require("control_device")
    stats["commands_sent"] += 1
    device = _devices.get(request.device_id)

    # Home Assistant path
    if HA_URL and HA_TOKEN:
        action_map = {
            "on": ("homeassistant", "turn_on"),
            "off": ("homeassistant", "turn_off"),
            "turn_on": ("homeassistant", "turn_on"),
            "turn_off": ("homeassistant", "turn_off"),
            "toggle": ("homeassistant", "toggle"),
            "set_brightness": ("light", "turn_on"),
            "set_temperature": (
                "water_heater" if request.device_id.startswith("water_heater.") else "climate",
                "set_temperature",
            ),
        }
        kind = request.device_id.split(".", 1)[0]
        named = kind.isidentifier() and request.action.isidentifier()  # 要拼进网址,只收名字
        domain_service = action_map.get(request.action) or ((kind, request.action) if named else None)
        if domain_service:
            domain, service = domain_service
            payload: Dict[str, Any] = {"entity_id": request.device_id}
            payload.update(request.params)
            result = await _ha_post(f"/services/{domain}/{service}", payload)
            return {"success": True, "result": result, "source": "home_assistant"}

    # In-memory fallback
    if not device:
        raise HTTPException(
            status_code=404,
            detail={"error": f"Device '{request.device_id}' not found", "success": False},
        )

    if request.action in ("on",):
        device["state"]["power"] = True
    elif request.action == "toggle":
        device["state"]["power"] = not device["state"].get("power", False)
    elif request.action == "off":
        device["state"]["power"] = False
    elif request.action == "set_brightness":
        device["state"]["brightness"] = request.params.get("brightness", 100)
    elif request.action == "set_temperature":
        device["state"]["temperature"] = request.params.get("temperature", 22.0)
    else:
        device["state"].update(request.params)

    device["state"]["last_action"] = request.action
    device["state"]["updated_at"] = datetime.now().isoformat()

    return {
        "success": True,
        "device_id": request.device_id,
        "action": request.action,
        "state": device["state"],
        "source": "in_memory",
    }


@app.get("/scenes")
async def list_scenes():
    """列出所有场景。"""
    _require("list_scenes")
    return {"success": True, "scenes": list(_scenes.values()), "count": len(_scenes)}


@app.post("/scenes/trigger")
async def trigger_scene(request: TriggerSceneRequest):
    """触发指定场景。如果配置了 HA，优先通过 HA 触发。"""
    _require("trigger_scene")
    if HA_URL and HA_TOKEN:
        result = await _ha_post(f"/services/scene/turn_on", {"entity_id": request.scene_id})
        return {"success": True, "result": result, "source": "home_assistant"}

    scene = _scenes.get(request.scene_id)
    if not scene:
        raise HTTPException(
            status_code=404,
            detail={"error": f"Scene '{request.scene_id}' not found", "success": False},
        )
    return {
        "success": True,
        "scene_id": request.scene_id,
        "triggered_at": datetime.now().isoformat(),
        "source": "in_memory",
    }


@app.post("/ha/call")
async def ha_call(request: HACallRequest):
    """直接调用 Home Assistant 服务。需要 HA 配置。"""
    _require("ha_call")
    payload: Dict[str, Any] = dict(request.data)
    if request.entity_id:
        payload["entity_id"] = request.entity_id
    result = await _ha_post(f"/services/{request.domain}/{request.service}", payload)
    return {"success": True, "result": result}


@app.get("/ha/states")
async def ha_states():
    """获取 Home Assistant 所有实体状态。需要 HA 配置。"""
    _require("ha_states")
    states = await _ha_get("/states")
    return {"success": True, "states": states, "count": len(states)}


# ─── 融合入口服务(fusion_entry 统一调用) ────────────────────────────────────


def _reload_ha_config() -> None:
    global HA_URL, HA_TOKEN
    HA_URL = os.getenv("HOME_ASSISTANT_URL", "").rstrip("/")
    HA_TOKEN = os.getenv("HOME_ASSISTANT_TOKEN", "")


def _http_exc_to_dict(exc: HTTPException) -> Dict[str, Any]:
    detail = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
    out = {"success": False}
    out.update(detail)
    return out


class SmartHomeService:
    """供 fusion_entry.execute(action, params) 统一调用的服务封装。

    与上面的 FastAPI 端点共用同一份 HA 配置与内存设备表;方法一律返回 dict、
    不向调用方抛 HTTPException(统一入口要的是可 JSON 化的结果,不是 HTTP 语义)。
    此前 fusion_entry 导入的这个类并不存在,统一入口一调 Node_27 就
    AttributeError——该类补上这条断链,让节点同时具备 HTTP(8027)与 fusion 两种身份。

    fusion 这条路跑在网关进程里,模块只导入一次;而 HA 地址/令牌是在面板上填的,
    保存后写进网关的环境变量。所以每次调用前重读一遍 —— 否则面板里填好了,
    智能体仍报"没配 HA",要重启网关才好。
    """

    async def discover(self) -> Dict[str, Any]:
        """发现设备:配置了 HA 就拉全量实体镜像进内存设备表,否则返回内存设备。"""
        _reload_ha_config()
        if HA_URL and HA_TOKEN:
            try:
                states = await _ha_get("/states")
            except HTTPException as exc:
                return _http_exc_to_dict(exc)
            for st in states or []:
                eid = st.get("entity_id", "")
                if not eid:
                    continue
                _devices[eid] = {
                    "device_id": eid,
                    "name": (st.get("attributes") or {}).get("friendly_name", eid),
                    "type": eid.split(".")[0],
                    "protocol": "home_assistant",
                    "ip_address": None,
                    "state": {"value": st.get("state", "")},
                    "online": st.get("state") not in ("unavailable", "unknown"),
                    "registered_at": datetime.now().isoformat(),
                }
            return {
                "success": True,
                "source": "home_assistant",
                "devices": list(_devices.values()),
                "count": len(_devices),
            }
        return {"success": True, "source": "in_memory", "devices": list(_devices.values()), "count": len(_devices)}

    async def devices(self) -> Dict[str, Any]:
        _reload_ha_config()
        return await list_devices()

    async def control(self, device_id: str, action: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        _reload_ha_config()
        try:
            return await control_device(ControlDeviceRequest(device_id=device_id, action=action, params=params or {}))
        except HTTPException as exc:
            return _http_exc_to_dict(exc)

    async def scene(self, scene_id: str) -> Dict[str, Any]:
        _reload_ha_config()
        try:
            return await trigger_scene(TriggerSceneRequest(scene_id=scene_id))
        except HTTPException as exc:
            return _http_exc_to_dict(exc)

    async def ha_call(
        self, domain: str, service: str, entity_id: Optional[str] = None, data: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        _reload_ha_config()
        try:
            return await ha_call(HACallRequest(domain=domain, service=service, entity_id=entity_id, data=data or {}))
        except HTTPException as exc:
            return _http_exc_to_dict(exc)

    async def states(self) -> Dict[str, Any]:
        _reload_ha_config()
        try:
            return await ha_states()
        except HTTPException as exc:
            return _http_exc_to_dict(exc)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
