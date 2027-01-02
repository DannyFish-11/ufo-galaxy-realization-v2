"""core/smart_home_tools.py — 智能体的智能家居工具:看家里有什么、开关它们。

缺口是什么
==========
下行控制早就有:``nodes/Node_27_SmartHome`` 经 Home Assistant 的 REST 开关设备;
上行也有:``core/ha_bridge.py`` 把 HA 实体镜像进设备列表。可两头之间,**智能体
够不着**:

* 智能体的节点工具只来自 NodeFabricRegistry 里声明了能力的节点,而启动器登记
  节点时能力表是空的 —— Node_27 在智能体的工具表里一个工具都没有;
* 就算直接去调,Node_27 的权限白名单只写了 HTTP 路由名(``control_device``),
  统一执行器那条路用的是 ``control``,被 fail-closed 拒掉。

于是"跟手表说一句'把客厅灯打开'"走不通:灯在设备列表里看得见,智能体却没有
任何工具能碰它。

这里补的是智能体那一端:三件具体的工具,只在配了 HA 时出现(没配就不广告死工具)。
执行一律走统一执行器 ``invoke_node("Node_27_SmartHome", …)``,不绕开任何一道门:
权限白名单、自治档位审批都照常生效。

审批:从哪说的就在哪批
======================
默认的自治档位(guided)下,Node_27 的"写"动作要人点头。问人只经 :mod:`core.approval_gate`
一个口:对着手表说的,在手表上问;在电脑上说的,在电脑面板上问(fail-closed:只有明确点了
"批准"才算)。批一次记「同一个动作 + 同一个设备」到这段对话结束 —— 开灯批过,再开不再问;
关灯是另一个动作,照样问。这里只给那一问配一句人话(「打开 客厅灯」)。

做完再读一次
============
HA 回「成功」只说明它收下了命令,不说明灯真的亮了(灯泡断电、网关掉线时照样回成功)。所以动完手再把这个设备的状态
读回来,读到什么交什么;和要它做到的对不上就算没做成(:data:`_LANDS`)。
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger("Galaxy.SmartHomeTools")

NODE_ID = "Node_27_SmartHome"

_POWER = {"turn_on": "打开", "turn_off": "关掉", "toggle": "切换"}

#: Home Assistant 里算「家里的设备」的种类,和每种能做的动作(说明里带上要给的参数)。
#: 动作名就是 HA 的服务名,节点照 ``<种类>/<动作>`` 发过去;新种类、新动作在这里加一行就行。
#: 不在这里的(太阳、区域、人、自动化、对话……)不是设备,不进设备列表。
DEVICE_ACTIONS: Dict[str, Dict[str, str]] = {
    "light": {**_POWER, "set_brightness": "调亮度(brightness_pct 0–100)"},
    "switch": _POWER,
    "fan": {**_POWER, "set_percentage": "调风速(percentage 0–100)"},
    "humidifier": {**_POWER, "set_humidity": "调湿度(humidity 0–100)"},
    "siren": _POWER,
    "climate": {**_POWER, "set_temperature": "调温度(temperature)"},
    "water_heater": {**_POWER, "set_temperature": "调温度(temperature)"},
    "cover": {
        "open_cover": "拉开",
        "close_cover": "拉上",
        "stop_cover": "停住",
        "set_cover_position": "调开合(position 0–100)",
    },
    "valve": {"open_valve": "打开", "close_valve": "关上"},
    "lock": {"lock": "锁上", "unlock": "开锁"},
    "media_player": {
        **_POWER,
        "media_play": "播放",
        "media_pause": "暂停",
        "media_next_track": "下一首",
        "volume_set": "调音量(volume_level 0–1)",
    },
    "vacuum": {"start": "开始清扫", "stop": "停下", "return_to_base": "回去充电"},
    "scene": {"activate": "启动场景"},
    "script": {"run": "运行"},
    "sensor": {},
    "binary_sensor": {},
    "camera": {},
}

#: 不分种类的短名(手表、旧提示词在用) → 上表里的名字。
_SHORT = {"on": "turn_on", "off": "turn_off", "run": "turn_on"}

CONTROL_ACTIONS = ("on", "off") + tuple(
    dict.fromkeys(a for acts in DEVICE_ACTIONS.values() for a in acts if a not in ("turn_on", "turn_off", "activate"))
)

#: 动作 → 一句说明(设备卡、审批那一问共用)。
ACTION_WORDS: Dict[str, str] = {a: w for acts in DEVICE_ACTIONS.values() for a, w in acts.items()}


#: 做完以后读到哪些状态算真到位(正在过去的也算)。不在表里的动作看不出来,只把读到的交上去,不下结论。
_LANDS: Dict[str, tuple] = {
    "turn_off": ("off", "standby"),
    "open_cover": ("open", "opening"),
    "close_cover": ("closed", "closing"),
    "open_valve": ("open", "opening"),
    "close_valve": ("closed", "closing"),
    "lock": ("locked", "locking"),
    "unlock": ("unlocked", "unlocking", "open", "opening"),
    "media_play": ("playing", "buffering"),
    "media_pause": ("paused", "idle"),
    "start": ("cleaning",),
    "return_to_base": ("returning", "docked"),
}
#: 隔多久再读一次:多数设备一秒内就变,慢的给到几秒。
_LOOK_AGAIN_S = (0.3, 0.7, 1.0, 2.0)
_SHOWN = (
    "brightness",
    "temperature",
    "current_temperature",
    "current_position",
    "percentage",
    "humidity",
    "volume_level",
)


def landed(action: str, state: str) -> Optional[bool]:
    """读到的状态说明它到位了没有;说明不了是 ``None``。"""
    if state in ("", "unknown", "unavailable"):
        return None
    if action in ("turn_on", "set_brightness"):
        return state != "off"
    return state in _LANDS[action] if action in _LANDS else None


def device_actions(entity_id: str) -> List[str]:
    """这个 HA 实体能做的动作;只能读状态的给 read_state,不是设备返回空表。"""
    acts = DEVICE_ACTIONS.get(entity_id.split(".", 1)[0])
    return [] if acts is None else list(acts) or ["read_state"]


#: 一次列给模型的设备上限。HA 里常有几百个实体(传感器、更新项……),全塞进上下文没有意义。
MAX_LISTED = 80


def home_tools_enabled() -> bool:
    """配了 HA(地址 + 令牌)才给智能体这组工具。"""
    return bool(os.getenv("HOME_ASSISTANT_URL", "").strip() and os.getenv("HOME_ASSISTANT_TOKEN", "").strip())


HOME_BUILTIN_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "home__devices",
            "description": (
                "List smart-home devices (lights, switches, climate, covers, scenes…) from Home Assistant, "
                "with their current state. Call this first to find the entity_id of the device the user means "
                "(match on the friendly name, e.g. '客厅灯'). Optional 'query' filters by name or entity_id, and also "
                "finds what is not a device (weather, sun, who is home…)."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Substring to filter by (optional)."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "home__control",
            "description": (
                "Operate a smart-home device: on/off/toggle, brightness, temperature, open or close covers, "
                "lock/unlock, media playback, vacuum. 'device' is the "
                "entity_id from home__devices (e.g. 'light.living_room'); a friendly name also works when it "
                "matches exactly one device. The user may be asked to approve on their watch first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device": {"type": "string", "description": "entity_id or exact friendly name"},
                    "action": {"type": "string", "enum": list(CONTROL_ACTIONS)},
                    "params": {
                        "type": "object",
                        "description": (
                            "Extra service data, e.g. {'brightness_pct': 40} for set_brightness, "
                            "{'temperature': 24} for set_temperature, {'position': 50} for set_cover_position, "
                            "{'volume_level': 0.3} for volume_set."
                        ),
                    },
                },
                "required": ["device", "action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "home__scene",
            "description": "Activate a Home Assistant scene by its entity_id (e.g. 'scene.movie_night').",
            "parameters": {
                "type": "object",
                "properties": {"scene": {"type": "string", "description": "scene entity_id"}},
                "required": ["scene"],
            },
        },
    },
]


async def _invoke(action: str, params: Dict[str, Any]) -> Any:
    from core.node_invocation import InvocationSource, invoke_node

    return await invoke_node(NODE_ID, action, params, invocation_source=InvocationSource.CAPABILITY)


def _unwrap(inv: Any) -> Dict[str, Any]:
    """统一执行器的结果 → ``{success, result|error}``。

    成功要两层都成功:执行器成功只说明节点被调到了;节点自己回的
    ``{"success": False}``(比如 HA 回 401)同样是失败,不能报成"已打开"。
    """
    if not inv.success:
        return {"success": False, "error": inv.error or "执行失败"}
    outer = inv.result if isinstance(inv.result, dict) else {}
    if outer.get("success") is False:
        return {"success": False, "error": outer.get("error") or "节点执行失败"}
    inner = outer.get("result", outer)
    if isinstance(inner, dict) and inner.get("success") is False:
        return {"success": False, "error": inner.get("error") or "Home Assistant 执行失败"}
    return {"success": True, "result": inner}


async def _states() -> Dict[str, Any]:
    out = _unwrap(await _invoke("states", {}))
    if not out["success"]:
        return out
    raw = out["result"].get("states", []) if isinstance(out["result"], dict) else []
    devices = [
        {
            "entity_id": s.get("entity_id", ""),
            "name": (s.get("attributes") or {}).get("friendly_name") or s.get("entity_id", ""),
            "state": s.get("state", ""),
        }
        for s in raw
        if isinstance(s, dict) and s.get("entity_id")
    ]
    return {"success": True, "devices": devices}


def _only_devices(entities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [e for e in entities if device_actions(e["entity_id"])]


def _filter(devices: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    q = query.strip().lower()
    if not q:
        return devices
    return [d for d in devices if q in d["entity_id"].lower() or q in str(d["name"]).lower()]


async def _resolve_entity(device: str) -> Dict[str, Any]:
    """``device`` → entity_id。已经是 entity_id(含点)就直接用;否则按名字唯一匹配。"""
    dev = device.strip()
    if dev.startswith("ha_") and "." in dev:  # 设备列表里 HA 实体的 device_id 形如 ha_<entity_id>
        dev = dev[3:]
    if "." in dev:
        from core.unified.device_manager import get_unified_device_manager

        known = get_unified_device_manager().get_device(f"ha_{dev}")  # 问人时说「开锁 大门」,不说 lock.door
        return {"success": True, "entity_id": dev, "name": known.device_name if known else dev}
    listed = await _states()
    if not listed["success"]:
        return listed
    exact = [d for d in listed["devices"] if str(d["name"]).strip().lower() == dev.lower()]
    if len(exact) == 1:
        return {"success": True, "entity_id": exact[0]["entity_id"], "name": exact[0]["name"]}
    candidates = exact or _filter(listed["devices"], dev)
    if not candidates:
        return {"success": False, "error": f"Home Assistant 里没有叫「{device}」的设备,先用 home__devices 查"}
    return {
        "success": False,
        "error": f"「{device}」对应多个设备,请用 entity_id 指定",
        "candidates": candidates[:10],
    }


async def _invoke_asking(action: str, params: Dict[str, Any], what: str) -> Dict[str, Any]:
    """调 Node_27;要批的话节点门当场问人,问的那一句是 ``what``。"""
    from core.approval_gate import interactive, label

    with interactive(), label(what):
        return _unwrap(await _invoke(action, params))


async def _look_back(entity_id: str, name: str, action: str, word: str) -> Dict[str, Any]:
    """动完手读回来的真实状态。对不上 → ``{success: False}``;读不到就照实说没读到。"""
    now: Dict[str, Any] = {}
    for wait in _LOOK_AGAIN_S:
        await asyncio.sleep(wait)
        out = _unwrap(await _invoke("states", {}))
        rows = (out.get("result") or {}).get("states") or [] if out["success"] else []
        now = next((s for s in rows if isinstance(s, dict) and s.get("entity_id") == entity_id), now)
        if landed(action, str(now.get("state") or "")) is not False and now:
            break
    state = str(now.get("state") or "")
    if state in ("", "unknown", "unavailable"):
        return {"now": f"命令发出去了,但读不到 {name} 现在的状态({state or '没有回音'}),不能说已经做到"}
    extra = {k: v for k, v in (now.get("attributes") or {}).items() if k in _SHOWN and v is not None}
    if landed(action, state) is False:
        why = f"命令收下了,但 {sum(_LOOK_AGAIN_S):.0f} 秒后读回来 {name} 还是 {state}:{word}没有做到(也可能它反应慢)"
        return {"success": False, "error": why, "now": {"state": state, **extra}}
    return {"now": {"state": state, **extra}}


async def dispatch_home_tool(action: str, arguments: Dict[str, Any], *, session_id: str = "") -> Dict[str, Any]:
    """执行 ``home__<action>``。"""
    args = arguments or {}
    if not home_tools_enabled():
        return {"success": False, "error": "没配 Home Assistant:在面板「设备」里填 HOME_ASSISTANT_URL 和令牌"}

    if action == "devices":
        listed = await _states()
        if not listed["success"]:
            return listed
        query = str(args.get("query") or "")
        found = _filter(listed["devices"], query) if query.strip() else _only_devices(listed["devices"])
        return {
            "success": True,
            "count": len(found),
            "devices": found[:MAX_LISTED],
            "truncated": len(found) > MAX_LISTED,
        }

    if action == "scene":
        scene = str(args.get("scene") or "").strip()
        if not scene:
            return {"success": False, "error": "home__scene 需要 scene"}
        return await _invoke_asking("scene", {"scene_id": scene}, f"启动场景 {scene}")

    if action == "control":
        act = str(args.get("action") or "").strip()
        if act not in CONTROL_ACTIONS:
            return {"success": False, "error": f"action 只能是 {', '.join(CONTROL_ACTIONS)}"}
        target = await _resolve_entity(str(args.get("device") or ""))
        if not target["success"]:
            return target
        service, can = _SHORT.get(act, act), DEVICE_ACTIONS.get(target["entity_id"].split(".", 1)[0], _POWER)
        starts = service == "turn_on" and ("activate" in can or "run" in can)  # 场景、脚本:「打开」就是启动它
        if act not in can and service not in can and not starts:
            return {"success": False, "error": f"{target['name']} 能做的是:{', '.join(can) or '只能读状态'}"}
        params = {"device_id": target["entity_id"], "action": service, "params": dict(args.get("params") or {})}
        word = (can.get(act) or can.get(service) or "启动").split("(")[0]
        out = await _invoke_asking("control", params, f"{word} {target['name']}")
        if out["success"]:
            out["entity_id"] = target["entity_id"]
            if not starts:  # 场景、脚本没有自己的开关状态可读
                out.update(await _look_back(target["entity_id"], target["name"], service, word))
        return out

    return {"success": False, "error": f"未知的 home 工具: home__{action}"}
