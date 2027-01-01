"""core/device_onboarding/agent_tools.py — 智能体的设备工具族 ``devices__*``。

智能体此前没有任何设备工具:能力总线里登记了每台设备的能力,可工具收集只收
MCP/技能/节点;资源表里从没放进过设备。这里不把几百个 ``device__<id>__<cap>``
灌进上下文,而是给一组元工具,对着同一份总览(``OnboardingService.overview``)工作:

    devices__list            每台成员一张整体卡(device_card)+ 候选
    devices__join            接入一个候选(需要人时返回要做什么)
    devices__ignore          不再提示某个候选
    devices__rename          给设备起你平时叫它的名字
    devices__remove          移除成员(该收回的都收回)
    devices__invoke          调某台设备的一个动作(按它是原生/桥接/驱动节点/MCP 驱动分别路由)
    devices__clipboard       把一台设备剪贴板里的文字放进另一台(含这台电脑)
    devices__delegate        把一整段目标交给装了桥接 Agent 的设备(它自己的本地循环)去做,等它的结果
    devices__plan            多步计划:每步用哪台设备、依赖哪几步 → 分层执行(同层并行、同一台设备串行)
    devices__invite          邀请一台新设备,按那台设备上跑什么分:App(配对码)/ 电脑客户端、载体、worker(配对码 + 一条命令)
    devices__acquire_driver  没有接入路径的候选:装一个 MCP 驱动(GitHub),或让模型写一个
    devices__bind_driver     把某个 MCP 工具认作这个候选的驱动,接入为成员

哪些步骤要人:
* 同意类(接入 edge worker、确认 HA 集成、移除成员)—— 在声明能回答提问的设备上问(fail-closed),没有就在对话里问,
  除非 ``GALAXY_ONBOARDING_AUTO=approve``(移除永远要问);
* 物理码、设备上确认、执行命令 —— 智能体做不了,如实返回"要人做什么";
* 生成驱动代码 —— 永远要问。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from core import nats_dispatch_bridge, outside_agents
from core.device_boundaries import one_at_a_time
from core.device_onboarding.gateway_address import gateway_http_base
from core.device_onboarding.models import CandidateStatus, HumanStep
from core.device_onboarding.service import _auto_allows, get_onboarding_service, onboarding_enabled
from core.device_onboarding.taxonomy import is_native_transport
from core.device_queue import DEFAULT_TIMEOUT_S

logger = logging.getLogger("Galaxy.Onboarding.AgentTools")


def _fn(name: str, description: str, properties: Dict[str, Any], required: Optional[List[str]] = None) -> Dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required or []},
        },
    }


DEVICES_BUILTIN_TOOLS: List[Dict[str, Any]] = [
    _fn(
        "devices__list",
        "List this system's devices. Each member comes as one card, taken from what the device itself reported: what "
        "it is (name, kind, and in its own words 'about'), what it can do (each action it reported, with a one-line "
        "'does' and, when it said so, what doing it means: 'effect' read / notify / act / send / danger, and "
        "'needs_human' when a person must tap on the device), what it cannot do right now and why ('unavailable'), "
        "how it is now ('status': online, network path and busy are what the center sees; battery, charging, "
        "screen_on, worn, in_call, interruptible (blocked / busy / neutral / free) and a 'note' are what the device "
        "itself reported, and a key it did not report is simply unknown), whether it can take a dispatched agent "
        "(can_take_agent), whether a question can be put to "
        "the person on it (answers_decisions), and what it did recently with what result. To show the person a line, "
        "use a device's action whose effect is 'notify'. You decide which device does what from these cards; only "
        "members that are online can be given work. Also lists candidates discovered nearby that are NOT members yet "
        "and what joining each would take.",
        {"include_ignored": {"type": "boolean", "description": "Also list candidates the user ignored."}},
    ),
    _fn(
        "devices__join",
        "Join a discovered candidate as a member. If a human step is needed (a pairing code to enter on the "
        "device, a physical setup code, a command to run) the result says exactly what to ask the user; call "
        "again with 'inputs' once they provide it.",
        {
            "candidate_id": {"type": "string"},
            "inputs": {
                "type": "object",
                "description": "Values the previous attempt asked for, e.g. {'code': 'MT:...'}",
            },
        },
        ["candidate_id"],
    ),
    _fn("devices__ignore", "Stop suggesting a candidate.", {"candidate_id": {"type": "string"}}, ["candidate_id"]),
    _fn(
        "devices__rename",
        "Give a member device the name the user calls it by (an empty name goes back to the one it reports).",
        {"device_id": {"type": "string"}, "name": {"type": "string"}},
        ["device_id", "name"],
    ),
    _fn(
        "devices__remove",
        "Remove a member: forget it, revoke its network identity and pairing. Asks the user first (on a device that "
        "can answer questions, otherwise in the conversation).",
        {"device_id": {"type": "string"}},
        ["device_id"],
    ),
    _fn(
        "devices__invoke",
        "Run one action on a member device (see its capabilities in devices__list). Routed by how the device "
        "is attached (native app, Home Assistant, driver node, MCP driver); permission gates still apply. device_id "
        "may also be a worker from devices__list ('worker:<name>' or 'worker:any'): several jobs can be sent to "
        "workers at once.",
        {
            "device_id": {"type": "string"},
            "action": {"type": "string"},
            "params": {"type": "object"},
            "timeout_s": {"type": "number", "description": "How long the action may take (default 30, max 600)"},
        },
        ["device_id", "action"],
    ),
    _fn(
        "devices__clipboard",
        "Copy the text on one device's clipboard (剪贴板) onto another device's clipboard, e.g. 'put what I just "
        "copied on the computer onto my phone'. Use 'computer' for the computer you are running on. Both devices must "
        "offer get_clipboard / set_clipboard. The text itself is not returned; to look at it, use devices__invoke "
        "get_clipboard.",
        {
            "from": {"type": "string", "description": "device_id, or 'computer'"},
            "to": {"type": "string", "description": "device_id, or 'computer'"},
        },
        ["from", "to"],
    ),
    _fn(
        "devices__delegate",
        "Hand a whole goal to a device that runs its own agent (can_take_agent and agent_installed on its card): it "
        "plans and carries it out locally, reports progress, and returns the result. Use this for multi-step work on "
        "that device; use devices__invoke for a single action. Constraints are passed along as-is (e.g. 'do not "
        "pay'); the device still asks its user before sending messages, calling or paying. If you already know the "
        "exact actions, give them as steps and the device runs them in order without planning.",
        {
            "device_id": {"type": "string"},
            "goal": {"type": "string", "description": "What to get done, in plain words"},
            "constraints": {"type": "array", "items": {"type": "string"}},
            "steps": {
                "type": "array",
                "description": "Optional: exact actions to run in order, from the device's own action list",
                "items": {
                    "type": "object",
                    "properties": {"action": {"type": "string"}, "params": {"type": "object"}},
                    "required": ["action"],
                },
            },
            "timeout_s": {"type": "number", "description": "How long to wait for the result (default 180, max 600)"},
        },
        ["device_id"],
    ),
    _fn(
        "devices__plan",
        "Run a multi-step plan across devices. You write the steps: each step uses one device and either one "
        "action (like devices__invoke, workers included) or a whole goal (like devices__delegate), and may depend on "
        "earlier steps. "
        "Steps whose dependencies are done run together; one device does one thing at a time. Returns each step's "
        "result or why it failed; steps that depend on a failed one are not run. If something failed, decide "
        "yourself: send a new plan with just the remaining steps, use another device, or ask the user. "
        "Plans are kept on disk and resumed after a restart; call with just plan_id to see where one stands.",
        {
            "plan_id": {"type": "string", "description": "Only to look up an existing plan (no steps)"},
            "goal": {"type": "string", "description": "What the whole plan is for"},
            "steps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "device_id": {"type": "string"},
                        "action": {"type": "string"},
                        "params": {"type": "object"},
                        "goal": {"type": "string"},
                        "constraints": {"type": "array", "items": {"type": "string"}},
                        "steps": {
                            "type": "array",
                            "description": "Optional, for a goal step: exact actions as in devices__delegate",
                            "items": {"type": "object"},
                        },
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                        "timeout_s": {"type": "number"},
                    },
                    "required": ["id", "device_id"],
                },
            },
        },
        [],
    ),
    _fn(
        "devices__invite",
        "Invite a new device the user wants to add(添加手机、手表、电脑;让手机、手表出门在外面也能连这台电脑). "
        "kind says what will run on it. app: it runs the Galaxy app — "
        "returns a one-time pairing code to enter in the app. Also call it when the user wants a phone or a watch "
        "to reach this computer away from home: if this computer is not signed in to Tailscale yet, it opens the "
        "sign-in page in the browser here and the link comes up in the conversation "
        "('away_from_home' says how that stands); "
        "nothing has to be installed. With network=true, for an older app that relies on the Tailscale app, also a "
        "one-time key and steps for it. client: a Windows, macOS or Linux computer the user wants you to "
        "operate (screen, mouse, keyboard) — returns one command with a pairing code to run on it; it finds this "
        "system on the LAN, joins the private network, starts on login, and you will be told in the conversation "
        "when it connects. carrier: a computer, Linux server or cloud host that takes an agent from you and carries "
        "out whole goals there (files in its own work folder, code only in a sandbox) — returns a pairing command; "
        "once it connects you can devices__delegate to it. worker: a headless machine with Docker that only runs "
        "code jobs in a sandbox — returns a pairing command; once approved it shows up under 'workers' in "
        "devices__list and takes jobs through devices__invoke / devices__plan. Needs 任务派发 switched on. "
        "this_computer: put the computer you are running on into the private network, so phones, watches and other "
        "computers reach it from anywhere (opens the sign-in page here when one is needed; safe to call again). "
        "agent: another AI program (Cursor, Claude Code, someone's A2A agent) that should be able to hand you work — "
        "returns a page to open on this computer; give its name.",
        {
            "kind": {"type": "string", "enum": ["app", "client", "carrier", "worker", "this_computer", "agent"]},
            "name": {"type": "string", "description": "agent only: what to call it, e.g. cursor"},
            "network": {"type": "boolean", "description": "app only: also return the private-network join steps"},
        },
        ["kind"],
    ),
    _fn(
        "devices__acquire_driver",
        "For a candidate no join path can handle. With no arguments: search the MCP tools already installed for "
        "ones that match this device. source_url: install an MCP driver from GitHub. generate=true (asks the user "
        "first): have one written and sandbox-tested. Then call devices__bind_driver. Once a kind of device has "
        "a driver, later devices of the same kind can be joined with devices__join directly.",
        {
            "candidate_id": {"type": "string"},
            "source_url": {"type": "string", "description": "GitHub URL of an MCP server/skill that controls it"},
            "generate": {"type": "boolean"},
        },
        ["candidate_id"],
    ),
    _fn(
        "devices__bind_driver",
        "Use an installed MCP tool as the driver of a candidate and join it as a bridged member.",
        {"candidate_id": {"type": "string"}, "tool": {"type": "string", "description": "MCP tool name"}},
        ["candidate_id", "tool"],
    ),
]


def devices_tools_for_agent() -> List[Dict[str, Any]]:
    """要给智能体的设备工具：设备接入平面开着才有 ``devices__list`` 等。

    和这台电脑的「跨设备」开关无关：那个开关只说电脑自己进不进设备网络，不限制智能体协调已加入的设备，
    所以也没有「请求打开跨设备」这种工具 —— 智能体不去开模式。"""
    return list(DEVICES_BUILTIN_TOOLS) if onboarding_enabled() else []


# ── 人在环 ───────────────────────────────────────────────────────────────────────


async def _ask(what: str, session_id: str) -> Optional[Dict[str, Any]]:
    """问人要不要做。批准返回 None;否则返回该交回给智能体的结果。

    * 在电脑上发起、面板也开着 → 就在面板上问(从哪发起就在哪批);
    * 这件事已经在对话里问过 → 按用户这一回合的原话判(规则见 conversation.py);
    * 有声明能回答提问的设备在线 → 在那上面问(阻塞等回答,fail-closed),同时在对话里说一声问了什么;
    * 都没有 → 在对话里问:本次不执行,交回一句要问用户的话,用户答了之后原样再调一次。
    """
    from core.device_onboarding.conversation import announce_soon, confirm_in_conversation, is_pending

    def _in_conversation() -> Optional[Dict[str, Any]]:
        v = confirm_in_conversation(what, session_id)
        if v["state"] == "approved":
            return None
        if v["state"] == "denied":
            return {"success": False, "error": "用户在对话里说不要,没有执行"}
        return {
            "success": False,
            "needs_confirmation": True,
            "ask_user": v["ask_user"],
            "next": "把 ask_user 原样问用户;用户回答之后,用同样的参数再调一次这个工具",
        }

    if is_pending(what, session_id):
        return _in_conversation()

    from core import approval_gate

    if approval_gate.started_here():
        outcome = await approval_gate.request_approval(key=f"devices:{what}", what=what, session_id=session_id)
        return None if outcome.approved else {"success": False, "error": f"没有执行:{outcome.reason}"}
    try:
        from core.interaction.pending_decision_registry import _discover_target_devices

        watch_up = bool(await _discover_target_devices())
    except Exception:  # noqa: BLE001 — 探不到能问的设备就在对话里问,不因此放行
        watch_up = False
    if not watch_up:
        return _in_conversation()

    from core.interaction.high_risk_confirmation import confirm_high_risk_tool

    announce_soon(f"我在设备上问你了:要{what}吗?")
    outcome = await confirm_high_risk_tool(tool_name=what, risk_level="设备接入", session_id=session_id)
    return None if outcome.approved else {"success": False, "error": f"没有执行:{outcome.reason}"}


# ── list ─────────────────────────────────────────────────────────────────────────


def _brief_candidate(c: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "candidate_id": c["candidate_id"],
        "name": c["name"],
        "type": c.get("aip_device_type"),
        "seen_via": c["source"],
        "present": c["present"],
        "status": c["status"],
        "join_path": c["join_path"] or None,
        "human_step": c["human_step"],
        "needs": (c.get("needs") or {}).get("what", ""),
    }


def _list(args: Dict[str, Any]) -> Dict[str, Any]:
    """每台成员一张整体卡(``device_card``),在线的排前;不按固定角色分组 —— 谁做什么由模型定。"""
    from core.device_onboarding.device_card import build_device_card
    from core.unified.device_manager import get_unified_device_manager

    ov = get_onboarding_service().overview(include_ignored=bool(args.get("include_ignored")))
    udm = get_unified_device_manager()
    views = sorted((v for vs in ov["groups"].values() for v in vs), key=lambda v: (not v["online"], v["name"]))
    cards = []
    for v in views:
        d = udm.get_device(v["device_id"])
        cards.append(build_device_card(v, dict(getattr(d, "metadata", None) or {})))
    out = {
        "success": True,
        "summary": ov["summary"],
        "members": cards,
        "candidates": [_brief_candidate(c) for c in ov["candidates"]],
    }
    outside = outside_agents.granted()
    if outside:
        out["outside_agents"] = [
            {"device_id": f"agent:{n}", "token_expires": time.strftime("%Y-%m-%d", time.localtime(t))}
            for n, t in outside.items()
        ]
    workers = nats_dispatch_bridge.worker_cards()
    if workers:
        out["workers"] = workers
    return out


# ── join / ignore / remove ──────────────────────────────────────────────────────


async def _join(args: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    svc = get_onboarding_service()
    cid = str(args.get("candidate_id") or "")
    cand = svc.candidates.get(cid)
    if cand is None:
        return {"success": False, "error": f"没有这个候选:{cid}(先 devices__list)"}
    if cand.human_step == HumanStep.APPROVE.value and cand.status == CandidateStatus.NEW.value:
        if not _auto_allows(HumanStep.APPROVE.value):
            stop = await _ask(f"把「{cand.name}」接入为设备", session_id)
            if stop:
                return stop
    out = await svc.join(cid, dict(args.get("inputs") or {}))
    outcome = out.get("outcome") or {}
    if outcome.get("kind") == "needs_human":
        needs = outcome.get("needs") or {}
        out["tell_user"] = f"{needs.get('what', '')} {needs.get('url', '')}".strip()
    return out


async def _remove(args: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    did = str(args.get("device_id") or "")
    from core.unified.device_manager import get_unified_device_manager

    if did.startswith(nats_dispatch_bridge.PREFIX):
        stop = await _ask(
            f"移除执行端「{did.removeprefix(nats_dispatch_bridge.PREFIX)}」(收回它领活的凭据)", session_id
        )
        return stop or await nats_dispatch_bridge.remove_worker(did)
    if did.startswith("agent:"):
        name = did.removeprefix("agent:")
        if name not in outside_agents.granted():
            return {"success": False, "error": f"没有给「{name}」发过令牌"}
        stop = await _ask(f"收回外面的智能体「{name}」的令牌(它就不能再来了)", session_id)
        return stop or {"success": outside_agents.revoke(name)}
    d = get_unified_device_manager().get_device(did)
    if d is None and get_onboarding_service().roster.get(did) is None:
        return {"success": False, "error": f"没有这个成员:{did}"}
    stop = await _ask(f"移除设备「{getattr(d, 'device_name', '') or did}」(同时收回它的网络身份)", session_id)
    if stop:
        return stop
    return await get_onboarding_service().remove(did)


# ── invoke:按接入方式路由 ─────────────────────────────────────────────────────


async def _invoke_home_assistant(d: Any, action: str, params: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    from core.smart_home_tools import device_actions, dispatch_home_tool

    entity = str((d.metadata or {}).get("ha_entity_id") or d.device_id.removeprefix("ha_"))
    if entity.startswith("scene.") or action in ("activate", "scene"):
        return await dispatch_home_tool("scene", {"scene": entity}, session_id=session_id)
    if action == "read_state":
        return await dispatch_home_tool("devices", {"query": entity}, session_id=session_id)
    act = {"turn_on": "on", "turn_off": "off"}.get(action, action)
    if action not in device_actions(entity) and act not in ("on", "off"):
        return {"success": False, "error": f"这个设备能做的是:{', '.join(device_actions(entity))}"}
    return await dispatch_home_tool(
        "control", {"device": entity, "action": act, "params": params}, session_id=session_id
    )


async def _invoke_mcp(d: Any, action: str, params: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    from core.autonomy_policy import autonomy_level, is_read_action
    from core.mcp_gateway import get_mcp_gateway

    tool = str((d.metadata or {}).get("driver_mcp_tool") or d.bridge_id.removeprefix("mcp:"))
    if autonomy_level().value != "autonomous" and not is_read_action(action):
        stop = await _ask(f"对「{d.device_name or d.device_id}」执行 {action}", session_id)
        if stop:
            return stop
    meta = d.metadata or {}
    return await get_mcp_gateway().execute_tool(
        tool,
        {
            "device": {
                "name": d.device_name,
                "addresses": meta.get("addresses", []),
                **(meta.get("driver_device") or {}),
            },
            "action": action,
            "params": params,
        },
    )


#: 桥类型前缀 → 下行调用方式。新桥 = 在这里加一行。
BRIDGE_INVOKERS: Dict[str, Callable[[Any, str, Dict[str, Any], str], Awaitable[Dict[str, Any]]]] = {
    "ha:": _invoke_home_assistant,
    "mcp:": _invoke_mcp,
}


def _action_limit(args: Dict[str, Any]) -> Optional[float]:
    """这一个动作说好最多做多久;没说为 ``None``(各条下发路径用自己的默认)。"""
    try:
        asked = float(args.get("timeout_s") or 0.0)
    except (TypeError, ValueError):
        return None
    return max(5.0, min(asked, 600.0)) if asked > 0 else None


async def _invoke(args: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    from core import file_passing
    from core.device_boundaries import member
    from core.unified.device_manager import get_unified_device_manager

    did = str(args.get("device_id") or "")
    action = str(args.get("action") or "").strip()
    params = dict(args.get("params") or {})
    limit = {k: v for k, v in {"timeout_s": _action_limit(args)}.items() if v}
    if nats_dispatch_bridge.is_worker(did):  # 执行端不是设备:没有屏幕也没有人,活在不联网的沙箱里做
        return await nats_dispatch_bridge.run_on_worker(did, action, params, session_id=session_id, **limit)
    # 边界 1(core/device_boundaries.py):在名册里、连着、开了准入的批准过 —— 不在线的设备不该先去问人要不要做
    stop = member(did)
    if stop:
        return stop
    d = get_unified_device_manager().get_device(did)
    if not action:
        return {"success": False, "error": "需要 action"}
    for prefix, invoker in BRIDGE_INVOKERS.items():
        if d.bridge_id.startswith(prefix):
            return await invoker(d, action, params, session_id)
    if is_native_transport(d.transport) or not d.transport:
        # 讲 AIP 的设备:先过边界(参数合不合设备说的格式、自发打扰的额度、按动作的 effect 与自治档位要不要
        # 先问人,core/device_boundaries.gate),再走规范派发链。它在名册里就是自己加入的成员 ——
        # 不看这台电脑的「跨设备」开关(那个开关只管电脑自己进不进网络)。
        from core.capabilities.canonical_dispatcher import get_canonical_dispatcher
        from core.device_boundaries import gate

        stop = await gate(did, action, params, session_id)
        if stop:
            return stop

        async def send(p: Dict[str, Any]) -> Dict[str, Any]:
            r = await get_canonical_dispatcher().dispatch(f"device__{did}__{action}", p, session_id=session_id, **limit)
            return r.as_legacy_dict()

        if action in (file_passing.SAVE, file_passing.SEND):
            return await file_passing.invoke(did, action, params, send)
        return await send(params)
    # 由驱动节点服务的设备:走统一执行器(白名单 + 自治档位照常)
    drv = get_onboarding_service()._driver_for(d)
    if drv.get("kind") != "node":
        return {"success": False, "error": f"「{d.device_name}」没有可用的驱动(试试 devices__acquire_driver)"}
    from core.node_invocation import InvocationSource, invoke_node

    inv = await invoke_node(
        drv["node"], action, {**params, "device_id": did}, invocation_source=InvocationSource.CAPABILITY
    )
    return {"success": inv.success, "result": inv.result, "error": inv.error}


# ── invite ───────────────────────────────────────────────────────────────────────


#: 早先按设备种类起的名字,照旧认:分的其实是那台设备上跑什么。
_INVITE_ALIASES = {"phone": "app", "watch": "app", "laptop": "client", "computer": "client"}


def _invite(args: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(args.get("kind") or "").lower()
    kind = _INVITE_ALIASES.get(kind, kind)
    if kind == "agent":
        from core.oauth_connectors import ticket_url

        name = outside_agents.clean_name(str(args.get("name") or ""))
        if not name:
            return {"success": False, "error": "给它起个名字(name),比如 cursor"}
        # 令牌不经过模型:在这台电脑的网页上由人点了才发,也只在那一页上看得到
        url = ticket_url(f"/api/v1/outside-agents/{name}/connect", f"agent:{name}")
        return {
            "success": True,
            "url": url,
            "tell_user": f"在这台电脑上打开 {url} ,点「允许」,照页面上写的填进「{name}」",
        }
    from core.agent_card import build_local_card, get_pairing_code_registry, to_link
    from core.headscale_join import JoinUnavailable, issue_join_key
    from core.tailnet_self_join import STARTUP_WAIT_S, ensure_joined

    if kind in ("this_computer", "app", "client", "carrier", "worker"):
        # 先让这台电脑自己在内网里:名片和命令里才有出门也走得通的那条地址
        away = ensure_joined(wait_s=STARTUP_WAIT_S, sign_in=True)
        if kind == "this_computer":
            return {"success": away["state"] in ("joined", "joining", "needs_login"), **away}
    if kind == "app":
        # 跑 Galaxy App 的设备:在 App 的接入页输配对码。App 自带进网能力的(配对时声明 tailnet),配对那一下
        # 自己拿钥匙;要靠系统里的 Tailscale App 进网的,智能体要了 network 才另给一把(不要不发,免得多一张凭证)。
        link = to_link(build_local_card())
        code, expires_at = get_pairing_code_registry().issue(link)
        out: Dict[str, Any] = {
            "success": True,
            "human_step": HumanStep.CONFIRM_ON_DEVICE.value,
            "code": code,
            "link": link,
            "expires_at": expires_at,
            "tell_user": (
                "在同一个 Wi-Fi 里:打开那台设备上的 Galaxy App,在接入页点「连接」,两边数字对得上就在这台电脑上点「接入」。"
                f"不在同一个网络:在那一页输入配对码 {code}(10 分钟内有效),再在这台电脑上点「接入」"
            ),
        }
        if args.get("network"):
            try:
                from core.tailnet_self_join import join_command_for

                out["network"] = join_command_for("android", issue_join_key())
            except JoinUnavailable as exc:
                out["network"] = {"skipped": exc.reason, "how_to_fix": exc.how_to_fix}
        out["away_from_home"] = away
        return out
    if kind == "client":
        # 电脑作为「相对主体」接进来:和手机同一条配对链。Windows / macOS / Linux 同一条命令
        # (device_client:连接层共用,本机怎么动手由执行插件决定)。同一局域网里客户端自己
        # 找主脑、两边核对数字,短命令连配对码都不用;不在一个网络里时用带码和地址的那条。
        card = build_local_card()
        link = to_link(card)
        code, expires_at = get_pairing_code_registry().issue(link)
        gateway = gateway_http_base(card)
        short = "python -m device_client --pair --install-autostart"
        full = f"python -m device_client --pair {code} --gateway {gateway} --install-autostart"
        return {
            "success": True,
            "human_step": HumanStep.RUN_COMMAND.value,
            "code": code,
            "expires_at": expires_at,
            "commands": [short, full],
            "away_from_home": away,
            "tell_user": (
                f"在那台电脑上(Windows、Mac、Linux 都一样,需要有本仓库和 Python)进到仓库目录,执行:{short} 。"
                "它会显示一个数字,和这台电脑上的对得上就点「接入」。"
                f"如果它说在局域网里找不到主脑,改用:{full} 。配对码 {code} 10 分钟内有效、只能用一次;"
                "之后它开机会自己连上,连上时我会在这里告诉你。"
            ),
        }
    if kind == "carrier":
        # Agent 载体:同一个 device_client,换成载体插件;和电脑同一条配对链。服务器上多半不在同一个局域网,
        # 所以命令带上主脑地址;也可以用 deploy/carrier 里的镜像跑在容器里。
        card = build_local_card()
        code, expires_at = get_pairing_code_registry().issue(to_link(card))
        gateway = gateway_http_base(card)
        native = f"python -m device_client --carrier --pair {code} --gateway {gateway}"
        # 先配对、再常驻:配对码只能用一次,带着它常驻的话容器一重启就配对失败、反复重启
        container = (
            "docker build -f deploy/carrier/Dockerfile -t galaxy-carrier . && "
            f"docker run --rm -v galaxy-carrier:/data galaxy-carrier --pair {code} --gateway {gateway} --no-run && "
            "docker run -d --restart unless-stopped --name galaxy-carrier -v galaxy-carrier:/data galaxy-carrier"
        )
        return {
            "success": True,
            "human_step": HumanStep.RUN_COMMAND.value,
            "code": code,
            "expires_at": expires_at,
            "commands": [native, container],
            "away_from_home": away,
            "tell_user": (
                f"在那台机器上的本仓库目录里执行:{native} 。想让它跑在容器里,改用:{container} 。"
                f"配对码 {code} 10 分钟内有效、只能用一次,跑起来后在这台电脑上点一下「接入」。装了 Docker 的,代码会在不联网的沙箱里跑;"
                "开机自启见 deploy/carrier/galaxy-carrier.service。连上时我会在这里告诉你。"
            ),
        }
    if kind == "worker":
        # 执行端:没有屏幕、只跑代码的机器。同一条配对链;点了接入之后拿到的是总线上它自己那一份、只能领活的凭据
        from core.master_brain import master_brain_enabled

        if not master_brain_enabled():
            return {
                "success": False,
                "error": "「任务派发」没开,执行端配上了也领不到活",
                "how_to_fix": "在设置里打开「任务派发」(GALAXY_MASTER_BRAIN_ENABLED),再邀请一次",
            }
        card = build_local_card()
        code, expires_at = get_pairing_code_registry().issue(to_link(card))
        run = "docker run -v /var/run/docker.sock:/var/run/docker.sock -v galaxy-worker:/data --network host"
        command = (
            "docker build -t galaxy-worker worker && "
            f"{run} --rm galaxy-worker --pair {code} --gateway {gateway_http_base(card)} --no-run && "
            f"{run} -d --restart unless-stopped --name galaxy-worker galaxy-worker"
        )
        return {
            "success": True,
            "human_step": HumanStep.RUN_COMMAND.value,
            "code": code,
            "expires_at": expires_at,
            "commands": [command],
            "away_from_home": away,
            "tell_user": (
                f"在那台机器上(要有 Docker 和本仓库的副本)的仓库目录里执行:{command} 。"
                f"配对码 {code} 10 分钟内有效、只能用一次,跑起来后在这台电脑上点一下「接入」。"
                "它得能连到这台电脑:同一个局域网,或者两边都在内网里。它只领代码任务,在不联网的沙箱里跑;连上时我会在这里告诉你。"
            ),
        }
    return {"success": False, "error": "kind 只能是 app / client / carrier / worker / this_computer / agent"}


# ── 驱动:获取与绑定 ─────────────────────────────────────────────────────────────


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:40] or "device"


async def _acquire_driver(args: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    svc = get_onboarding_service()
    cand = svc.candidates.get(str(args.get("candidate_id") or ""))
    if cand is None:
        return {"success": False, "error": "没有这个候选"}
    url = str(args.get("source_url") or "").strip()
    if url:
        from core.github_installer import get_github_installer

        res = await get_github_installer().install(url=url)
        ok = bool(res.get("success"))
        return {
            "success": ok,
            "install": {
                k: res.get(k) for k in ("name", "type", "install_state", "failure_reason", "error") if k in res
            },
            **({"next": "用 devices__bind_driver 指定其中控制这台设备的 MCP 工具"} if ok else {}),
        }
    if args.get("generate"):
        stop = await _ask(f"为「{cand.name}」生成一个驱动程序(模型写代码,沙箱测试后加载)", session_id)
        if stop:
            return stop
        from core.mcp_gateway import get_mcp_gateway

        tool = f"driver_{_slug(cand.aip_device_type + '_' + (cand.name or cand.key))}"
        res = await get_mcp_gateway().handle_capability_gap(
            tool,
            {
                "description": (
                    f"Control the device '{cand.name}' (type {cand.aip_device_type}, seen via {cand.source}, "
                    f"addresses {cand.addresses}). Input: {{device, action, params}}. Return {{success, result|error}}."
                ),
                "properties": cand.properties,
            },
        )
        if not res.get("success"):
            return {"success": False, "error": res.get("error") or "驱动生成失败", "detail": res}
        return await _bind_driver({"candidate_id": cand.candidate_id, "tool": res.get("tool_name", tool)})
    from core.device_onboarding.drivers import search_installed

    found = await search_installed(cand)
    if found:
        return {
            "success": True,
            "installed_matches": found,
            "next": "已装的工具里有这些可能对得上;确认是哪个后用 devices__bind_driver 绑定。都不对的话给 source_url 或 generate=true",
        }
    return {
        "success": False,
        "error": "已装的 MCP 工具里没有对得上的。给一个 GitHub 上控制这类设备的 MCP 服务地址(source_url),"
        "或 generate=true 让我写一个(会先问你)",
    }


async def _bind_driver(args: Dict[str, Any]) -> Dict[str, Any]:
    from core.device_onboarding.drivers import bind_member

    svc = get_onboarding_service()
    cand = svc.candidates.get(str(args.get("candidate_id") or ""))
    tool = str(args.get("tool") or "").strip()
    if cand is None or not tool:
        return {"success": False, "error": "需要 candidate_id 与 tool"}
    member = bind_member(cand, tool, svc)
    return {"success": True, "device_id": member.device_id, "driver": tool}


# ── 分发 ─────────────────────────────────────────────────────────────────────────


async def dispatch_devices_tool(action: str, arguments: Dict[str, Any], *, session_id: str = "") -> Dict[str, Any]:
    if not onboarding_enabled():
        return {"success": False, "error": "设备接入平面已关闭(GALAXY_ONBOARDING_ENABLED=false)"}
    args = dict(arguments or {})
    try:
        if action == "list":
            return _list(args)
        if action == "join":
            return await _join(args, session_id)
        if action == "ignore":
            return get_onboarding_service().ignore(str(args.get("candidate_id") or ""))
        if action == "rename":
            return get_onboarding_service().rename(str(args.get("device_id") or ""), str(args.get("name") or ""))
        if action == "remove":
            return await _remove(args, session_id)
        if action == "invoke":
            did = str(args.get("device_id") or "")
            if nats_dispatch_bridge.is_worker(did):  # 同时做几件由执行端自己定,不进「一台设备一件事」的队列
                return await _invoke(args, session_id)
            # 边界 5:同一台设备一次只做一件事(每台设备一个队列),不同设备照样并行;一定有结果
            limit = _action_limit(args)  # 设备回话的期限在里层;队列这层只多留一点
            return await one_at_a_time(
                did, lambda: _invoke(args, session_id), timeout=max(DEFAULT_TIMEOUT_S, limit + 10) if limit else None
            )
        if action == "clipboard":
            from core.device_orchestrator import get_device_orchestrator

            return await get_device_orchestrator().sync_clipboard(
                str(args.get("from") or ""), str(args.get("to") or ""), session_id=session_id
            )
        if action == "delegate":
            from core.phone_bridge import DEFAULT_DELEGATE_TIMEOUT_S, delegate

            device_id = str(args.get("device_id") or "")
            timeout = float(args.get("timeout_s") or DEFAULT_DELEGATE_TIMEOUT_S)
            return await one_at_a_time(
                device_id,
                lambda: delegate(
                    device_id,
                    str(args.get("goal") or ""),
                    constraints=list(args.get("constraints") or []),
                    timeout=timeout,
                    session_id=session_id,
                    steps=list(args.get("steps") or []),
                ),
                timeout=timeout + 10,
            )
        if action == "plan":
            from core.task_plan import run_plan

            return await run_plan(args, session_id)
        if action == "invite":
            return await asyncio.to_thread(_invite, args)
        if action == "acquire_driver":
            return await _acquire_driver(args, session_id)
        if action == "bind_driver":
            return await _bind_driver(args)
    except Exception as exc:  # noqa: BLE001 — 工具失败要作为结果回给智能体,不能炸掉对话
        logger.warning("devices__%s 失败: %s", action, exc)
        return {"success": False, "error": str(exc)}
    return {"success": False, "error": f"未知的设备工具: devices__{action}"}
