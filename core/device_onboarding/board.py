"""core/device_onboarding/board.py — 给人看的设备总表:有哪些设备、各自怎么样、手上有哪几件事、用着哪几台。

面板上「设备」那一处的全部数据都从这里来(随 ``panel_feed`` 推送)。不另存一份,取自已有的权威:

    设备和名字    接入平面的名册(``service.member_view``)、消息总线上的执行端
    怎么样        ``device_card.status_now``:在线、走哪条路连着、电量
    在做什么      ``device_card.live_dispatches``:发给它、还没回来的那些
    几件事        ``core.carry_on`` 此刻在做的事,和 ``core.task_plan`` 没做完的计划

家里的灯、插座这类被接入的设备可能有几百个,只报数量。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List

from core.device_onboarding.device_card import ACTION_GLOSSARY, form_of, live_dispatches, status_now

logger = logging.getLogger("Galaxy.Onboarding.Board")

THIS_COMPUTER = "desktop_local"
_TITLE_CHARS = 80
#: 只说明它在网里、不能拿来说话的通道
_ONLY_SEEN = ("lan", "tailnet")


def build_board() -> Dict[str, Any]:
    from core.device_onboarding.service import get_onboarding_service

    svc = get_onboarding_service()
    overview = svc.overview()
    now = time.time()
    live = live_dispatches()
    works = _works(live)
    devices = [_this_computer(now, live, works)]
    devices += [_row(v, now, live) for g in ("subjects", "members", "observers") for v in overview["groups"][g]]
    devices += _workers()
    bridged = overview["groups"]["bridged"]
    return {
        "devices": devices,
        "works": works,
        "bridged_devices": {"total": len(bridged), "online": sum(1 for v in bridged if v["online"])},
        "onboarding": overview["summary"],
    }


def _doing(device_id: str, live: List[Dict[str, Any]]) -> List[str]:
    return [_says(x) for x in live if x["device_id"] == device_id]


def _says(one: Dict[str, Any]) -> str:
    return str(one.get("title") or ACTION_GLOSSARY.get(one["action"]) or one["action"])[:_TITLE_CHARS]


def _this_computer(now: float, live: List[Dict[str, Any]], works: List[Dict[str, Any]]) -> Dict[str, Any]:
    from core.device_names import given
    from core.tailnet_node import get_tailnet_node

    return {
        "id": THIS_COMPUTER,
        "name": given(THIS_COMPUTER) or "这台电脑",
        "kind": "computer",
        "state": "online",
        "path": "local",
        "away": bool(get_tailnet_node().ip),
        "last_seen": int(now * 1000),
        # 没派给别的设备的事,就是在它上面做
        "doing": _doing(THIS_COMPUTER, live) + [w["title"] for w in works if not w["devices"] and not w.get("waiting")],
    }


def _row(view: Dict[str, Any], now: float, live: List[Dict[str, Any]]) -> Dict[str, Any]:
    from core.unified.device_manager import get_unified_device_manager

    device_id = view["device_id"]
    known = get_unified_device_manager().get_device(device_id)
    status = status_now(view, dict(getattr(known, "metadata", None) or {}), now)
    channels = view["channels"]
    linked = any(on for name, on in channels.items() if name not in _ONLY_SEEN)
    # 看得见它在网里、但没和智能体连着(App 没开):和「在线」是两件事,派不了活
    state = "online" if linked or (view["online"] and not channels) else "seen" if view["online"] else "offline"
    path = status.get("network", "") if state == "online" else ""
    return {
        "id": device_id,
        "name": view["name"],
        "kind": form_of(view),
        "state": state,
        "path": path,
        # 在私有网络里 = 出门也连得上
        "away": "tailnet" in channels or path == "tailnet",
        "battery": round(status["battery"] * 100) if "battery" in status else None,  # 设备报 0–1,给人看百分数
        # null:从没报到过,与 0 秒前是两件事
        "last_seen": int(view["last_seen"] * 1000) if view.get("last_seen") else None,
        "doing": _doing(device_id, live),
    }


def _workers() -> List[Dict[str, Any]]:
    from core.nats_dispatch_bridge import worker_cards

    return [
        {
            "id": w["device_id"],
            "name": w["name"],
            "kind": "worker",
            "state": "online",
            "path": "bus",
            "away": False,
            "last_seen": None,
            "doing": ["跑代码"] * w["running_now"],
        }
        for w in worker_cards()
    ]


def _works(live: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """此刻手上的每一件事:原话、从哪台发起、用着哪几台、到哪一步。"""
    from core.carry_on import asked, get_unfinished
    from core.task_plan import unfinished_plans

    plans = {p["plan_id"]: p for p in unfinished_plans()}
    works = []
    for e in get_unfinished().in_hand():
        mine = [x for x in live if x["work"] == e["id"]]
        plan = next((plans.pop(x["plan_id"]) for x in mine if x.get("plan_id") in plans), None)
        works.append(
            {
                "id": e["id"],
                "title": asked(e)[:_TITLE_CHARS],
                "from": e.get("device_id") or THIS_COMPUTER,
                "since": int(float(e.get("at") or 0) * 1000),
                "devices": _once(x["device_id"] for x in mine),
                "steps": len(e.get("steps") or []),
                "waiting": e["waiting"],
                "of": 0,
                **(_progress(plan) if plan else {}),
            }
        )
    for p in plans.values():  # 重启后接着做的:发起它的那段对话已经不在了
        works.append(
            {
                "id": p["plan_id"],
                "title": str(p.get("goal") or "一份多步计划")[:_TITLE_CHARS],
                "from": "",
                "since": int(float(p.get("created_at") or 0) * 1000),
                "devices": _once(s["device_id"] for s in p["steps"] if s["status"] == "running"),
                **_progress(p),
            }
        )
    return sorted(works, key=lambda w: w["since"])


def _progress(plan: Dict[str, Any]) -> Dict[str, int]:
    return {"steps": sum(s["status"] not in ("pending", "running") for s in plan["steps"]), "of": len(plan["steps"])}


def _once(ids: Any) -> List[str]:
    return list(dict.fromkeys(i for i in ids if i))
