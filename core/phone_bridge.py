"""core/phone_bridge.py — 手机接管与对话桥接(跨设备整体方案阶段 3)。

所有者最初的设计:手机打开跨设备并登录后,中心派一个 Agent 到手机;手机上的 agent runtime 接管本地
正在跑的上下文,把本地这一整套并进网络。从此手机上的对话就是和中心智能体的对话,上下文还是那一份。

全部走对外 A2A(:mod:`core.a2a_link`),四段:

1. **接入握手**:手机报完能力 → 中心发 ``agent_dispatch``(桥接 Agent 的说明:代表哪个中心智能体、
   A2A 链路号、手机本地有哪些动作、自治档位与要人确认的动作)→ 手机回 ``agent_installed``;
2. **上交上下文**:手机发 ``context_handoff``(最近对话、正在跑的本地循环进度、最近几次本地执行)→
   并进对话主线(:func:`core.session_memory_facade.record_session_turn`,智能体读的就是它);
3. **对话桥接**:手机上说的话(``conversation``)进中心智能体的对话主线,回答以 ``conversation`` 回到
   手机界面;来源是 ``device_chat`` —— 算人发起的回合,不进电脑三态(设备上说的话都是同一套来源分类)。
   话一律先到中心;手机同时自己判断这件事是不是它单独就能做完,是就要过去(``take``):中心还没动手就让给它
   (``taken``),省掉一来一回,做完的结果照样回到对话主线;中心已经动手的不让。
   中心要手机做一整段事时用 ``devices__delegate``(``delegate_goal`` → 手机本地循环 →
   ``delegate_progress`` / ``delegate_result``);
4. **交还**:手机要关跨设备时发 ``context_return``(``body.request = true``)→ 中心交还摘要与没做完的事。

Agent 载体(阶段 5:别的电脑、Linux 服务器、云主机上的 ``python -m device_client --carrier``)走同一套:
报能力时声明 ``bridge_agent`` → 派过去 → ``devices__delegate`` 交整段目标。载体上的推理加行动循环要模型时
发 ``tool_call``(``llm.chat``),中心用自己的模型答(钥匙只在中心)。

链路和对话是两回事:A2A **链路**号是 ``bridge:<设备号>``(一台设备一条,不分设备是什么);设备上说的话进
**对话主线**(:func:`core.conversation_mainline.window_conversation_id`),和电脑、手表是同一份上下文。
来源都是 ``device_chat``。

手机上那一半在 ufo-galaxy-android ``shared-protocol/.../bridge/BridgeAgentRuntime.kt``;载体那一半在
``device_client/carrier_agent.py``。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from core import a2a_link as a2a
from core.presence_stop import CALLED_OFF, answer_for_device

logger = logging.getLogger("Galaxy.PhoneBridge")

BRIDGE_VERSION = "bridge/1"
#: 设备上(经桥接 Agent)说的话进中心时的来源名:算人发起的回合,不进电脑三态(见 core/presence_line.py)。
BRIDGE_CHAT_SOURCE = "device_chat"
#: 要人确认才做的手机动作(发给别人的、花钱的、删东西的)。
CONFIRM_ACTIONS = ("sms", "phone_call", "payment", "send_message", "delete")
MAX_RETURN_TURNS = 8
#: 交接时最多列手机上正在做的几件事(手机同时能做的就几件)
MAX_HANDED_TASKS = 8
DEFAULT_DELEGATE_TIMEOUT_S = 180.0
MAX_DELEGATE_TIMEOUT_S = 600.0
#: 一次 llm.chat 带上来的消息总长上限(字符);载体的推理加行动循环每轮都会带上之前的轮次。
MAX_LLM_CHARS = 60000
#: 设备刚(重新)登记、还没报能力时,委派最多等它报能力多久(秒;登记后约半秒就报)。
REPORT_WAIT_S = 3.0
#: 声明过 / 装过桥接 Agent 的设备还没(重新)装上时,委派最多等它装上多久(秒)。
REINSTALL_WAIT_S = 15.0

# 事件循环只持后台任务的弱引用,不留强引用会被 GC 掉
_tasks: Set["asyncio.Task[Any]"] = set()


def bridge_session_id(device_id: str) -> str:
    """这台设备的 A2A 链路号。只标识链路;设备上说的话归对话主线,不记在这个号下。"""
    return f"bridge:{device_id}"


@dataclass
class _Bridge:
    device_id: str
    session_id: str
    dispatch_msg_id: str = ""
    installed: bool = False
    installed_at: float = 0.0
    handoff_at: float = 0.0
    handoff_turns: int = 0
    seen_turns: Set[str] = field(default_factory=set)
    delegations: Dict[str, "asyncio.Future[Dict[str, Any]]"] = field(default_factory=dict)
    progress: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    until: Dict[str, float] = field(default_factory=dict)  # 交给它的每件事最晚什么时候要结果(monotonic)
    talking: Dict[str, str] = field(default_factory=dict)  # 还没回话的那几句:消息编号 → 原话
    returned_at: float = 0.0


def _conversation() -> str:
    """设备上说的话此刻归哪条对话:主线。每次现取 —— 人在电脑上开了新对话,手机跟着过去。"""
    from core.conversation_mainline import window_conversation_id

    return window_conversation_id()


_bridges: Dict[str, _Bridge] = {}
#: 设备(重新)登记的时刻,报完能力就删:这段时间里它能不能接 Agent 还不知道(登记会换掉元数据)。
_registered_at: Dict[str, float] = {}


def _bridge(device_id: str) -> _Bridge:
    b = _bridges.get(device_id)
    if b is None:
        b = _bridges[device_id] = _Bridge(device_id, bridge_session_id(device_id))
    return b


def bridge_state(device_id: str) -> Dict[str, Any]:
    """这台设备上的桥接 Agent 现在怎么样(设备卡与诊断看)。"""
    b = _bridges.get(device_id)
    if b is None:
        return {"installed": False}
    return {
        "installed": b.installed,
        # 这次进程里装上过:刚重连、还没重新装上的那几百毫秒里,它照样是能接 Agent 的设备
        "hosted": b.installed_at > 0,
        "session_id": b.session_id,
        "handoff_turns": b.handoff_turns,
        "open_delegations": sorted(b.delegations),
    }


def reset_bridges() -> None:
    """测试用。"""
    _bridges.clear()
    _registered_at.clear()


def _member(device_id: str) -> Optional[Dict[str, Any]]:
    """这台成员的视图与元数据;不在名册里返回 None。"""
    try:
        from core.device_onboarding.service import get_onboarding_service
        from core.unified.device_manager import get_unified_device_manager

        d = get_unified_device_manager().get_device(device_id)
        if d is None:
            return None
        return {"view": get_onboarding_service().member_view(d), "metadata": dict(d.metadata or {})}
    except Exception as exc:  # noqa: BLE001
        logger.debug("phone bridge: member %s unavailable: %s", device_id, exc)
        return None


def _can_take_agent(device_id: str) -> bool:
    from core.device_onboarding.device_card import can_take_agent

    b = _bridges.get(device_id)
    if b is not None and b.installed_at > 0:
        return True  # 装上过;重新登记会先换掉元数据,报能力那一帧还没到
    m = _member(device_id)
    return bool(m) and can_take_agent(m["view"], m["metadata"])


def _spec(device_id: str) -> Dict[str, Any]:
    """桥接 Agent 的说明。"""
    tools: List[Dict[str, str]] = []
    m = _member(device_id)
    if m:
        try:
            from core.device_onboarding.device_card import build_device_card

            tools = build_device_card(m["view"], m["metadata"]).get("actions", [])
        except Exception as exc:  # noqa: BLE001 — 说明里少了动作清单不该挡住握手
            logger.debug("phone bridge: action list unavailable for %s: %s", device_id, exc)
    try:
        from core.autonomy_policy import autonomy_level

        autonomy = autonomy_level().value
    except Exception:  # noqa: BLE001
        autonomy = "guided"
    return {
        "bridge_version": BRIDGE_VERSION,
        "center_agent": a2a.CENTER_AGENT,
        "session_id": bridge_session_id(device_id),
        "tools": tools,
        "autonomy": autonomy,
        "confirm_actions": list(CONFIRM_ACTIONS),
        "conversation": {"uplink": a2a.Kind.CONVERSATION.value, "source": BRIDGE_CHAT_SOURCE},
        "context_handoff": ["dialog", "tasks", "loop_progress", "trajectory"],
    }


async def dispatch_bridge(device_id: str) -> bool:
    """中心 → 手机:派一个桥接 Agent 过去。只派给能接 Agent 的设备;上一份还没确认的不重派。

    每次手机(重新)报能力都会走到这里:手机那边已经装着时只回一句「装着呢」,上下文不会再交一遍。
    """
    if not _can_take_agent(device_id):
        return False
    b = _bridge(device_id)
    link = a2a.link_for(device_id, b.session_id)
    if b.dispatch_msg_id and any(e.msg_id == b.dispatch_msg_id for e in link.unacked()):
        return False  # 上一份还在路上(重新登记时 a2a.resend_unacked 已经补发)
    env, _sent = await a2a.send(device_id, a2a.Kind.AGENT_DISPATCH, _spec(device_id), session_id=b.session_id)
    b.dispatch_msg_id = env.msg_id
    return True


def declares_bridge_support(capability_report: Dict[str, Any]) -> bool:
    """设备在报能力时声明了能装桥接 Agent(``bridge_agent: "bridge/1"``,顶层或 payload 里)。"""
    payload = capability_report.get("payload") if isinstance(capability_report.get("payload"), dict) else {}
    declared = capability_report.get("bridge_agent") or payload.get("bridge_agent") or ""
    return str(declared).split("/")[0] == BRIDGE_VERSION.split("/")[0]


def note_registered(device_id: str) -> None:
    """设备(重新)登记上了:它那边的 Agent 是不是还在,要等它回了这次的派遣才算数。

    不重置的话,重连后、报能力之前的那一小段里,中心会以为 Agent 还装着(载体进程可能已经换了一个)。
    """
    _registered_at[device_id] = time.monotonic()
    b = _bridges.get(device_id)
    if b is not None:
        b.installed = False


def note_reported(device_id: str) -> None:
    """设备报完能力了(能不能接 Agent 此刻已知)。"""
    _registered_at.pop(device_id, None)


def _declared(device_id: str) -> bool:
    m = _member(device_id)
    return bool(m) and m["metadata"].get("can_host_agent") is True


async def _settle(device_id: str) -> None:
    """委派前等设备说清楚:刚登记、还没报能力的等它报;声明过或装过桥接 Agent、还没(重新)装上的等它装上。

    真后端实测查出:后端重启或设备重连后的那半秒里,交整段目标会被当场拒成「不能接整段目标」。
    从没声明过的设备(「手和眼」式电脑、旧版 App)不等,照样当场说明。
    """
    since = _registered_at.get(device_id)
    while device_id in _registered_at and since is not None and time.monotonic() - since < REPORT_WAIT_S:
        await asyncio.sleep(0.1)
    b = _bridges.get(device_id)
    if (b is not None and b.installed) or not ((b is not None and b.installed_at > 0) or _declared(device_id)):
        return
    deadline = time.monotonic() + REINSTALL_WAIT_S
    while time.monotonic() < deadline and not (device_id in _bridges and _bridges[device_id].installed):
        await asyncio.sleep(0.2)


def schedule_dispatch(device_id: str) -> None:
    """报能力的入口里调:在后台派,不挡住这条连接上后面的帧。"""
    try:
        task = asyncio.get_running_loop().create_task(dispatch_bridge(device_id))
    except RuntimeError:
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# ── 手机发来的 ─────────────────────────────────────────────────────────────────


async def _on_installed(device_id: str, env: a2a.Envelope) -> None:
    b = _bridge(device_id)
    b.installed = True
    b.installed_at = time.time()
    resumed = bool(env.body.get("resumed"))
    logger.info(
        "phone bridge %s on %s (%s)", "resumed" if resumed else "installed", device_id, env.body.get("runtime") or ""
    )


def _turn_key(role: str, text: str, ts: Any) -> str:
    return hashlib.sha1(f"{role}\x00{ts}\x00{text}".encode("utf-8")).hexdigest()


def _render_state_note(body: Dict[str, Any]) -> str:
    """把手机交上来的进度 / 轨迹写成一句给智能体看的话。"""
    parts = []
    tasks = [t for t in body.get("tasks") or [] if isinstance(t, dict)] if isinstance(body.get("tasks"), list) else []
    if tasks:
        shown = "\n".join(
            f"- {t.get('goal', '')} [{t.get('status', '')}"
            + (f",第 {t['step']} 步" if t.get("step") else "")
            + "]"
            + "".join(f";{t[k]}" for k in ("progress", "question") if t.get(k))
            + f"(task_id {t.get('task_id', '')})"
            for t in tasks[:MAX_HANDED_TASKS]
        )
        parts.append(f"手机上正在做,现在归你管(进度用 running_tasks 看,补话用 tell_task,停用 stop_task):\n{shown}\n")
    progress = body.get("loop_progress")
    if isinstance(progress, dict) and progress:
        step, total, action = progress.get("step"), progress.get("total"), progress.get("action")
        parts.append(f"手机上正在跑的本地任务:第 {step}/{total} 步" + (f"({action})" if action else ""))
    traj = body.get("trajectory")
    if isinstance(traj, list) and traj:
        items = []
        for t in traj[-5:]:
            if isinstance(t, dict):
                items.append(f"{t.get('action', '')}[{t.get('status', '')}]")
            else:
                items.append(str(t))
        parts.append("手机最近自己做过:" + ";".join(items))
    return "(手机交接过来的本地状态)" + " · ".join(parts) if parts else ""


async def _on_context_handoff(device_id: str, env: a2a.Envelope) -> None:
    from core.session_memory_facade import record_session_turn

    b = _bridge(device_id)
    body = env.body
    conversation = _conversation()
    dialog = body.get("dialog") if isinstance(body.get("dialog"), list) else []
    count = 0
    for turn in dialog:
        if not isinstance(turn, dict):
            continue
        role = "assistant" if str(turn.get("role")) in ("assistant", "agent", "local_model") else "user"
        text = str(turn.get("text") or turn.get("content") or "").strip()
        if not text:
            continue
        key = _turn_key(role, text, turn.get("ts"))
        if key in b.seen_turns:
            continue  # 重连后又交了一遍的,不重复记
        b.seen_turns.add(key)
        await record_session_turn(
            conversation_session_id=conversation,
            role=role,
            content=text,
            device_id=device_id,
            trace_id=env.trace_id,
            metadata={"source": "phone_handoff", "local_ts": turn.get("ts")},
        )
        count += 1
    note = _render_state_note(body)
    if note:
        await record_session_turn(
            conversation_session_id=conversation,
            role="system",
            content=note,
            device_id=device_id,
            trace_id=env.trace_id,
            metadata={"source": "phone_handoff"},
        )
    b.handoff_turns += count
    b.handoff_at = time.time()
    logger.info("phone bridge: %s handed over %d turn(s)", device_id, count)


def _has_to_wait(conversation: str) -> bool:
    """这条对话正有一轮在想、还没动手:新来的要排队,得告诉人一声。已经动手做事的那种不用等(core/side_talk.py)。"""
    from core.session_execution_lane import get_session_execution_lane_manager
    from core.side_talk import busy_acting

    lane = get_session_execution_lane_manager().snapshot(conversation)
    return bool(lane and lane.get("locked")) and not busy_acting(conversation)


#: 只发了照片、文件,没写话
JUST_FILES = "(只发来了东西,没写话)"


def _picture(path: str) -> Any:
    """手机发来的一张照片,摆正、缩到模型真正会看的大小;不是图、读不出来的返回 None。"""
    from PIL import Image, ImageOps

    from core.agent.multimodal_messages import MODEL_IMAGE_EDGE
    from core.schemas.multimodal import MultiModalImage

    try:
        with Image.open(path) as img:
            img.draft("RGB", (MODEL_IMAGE_EDGE * 2, MODEL_IMAGE_EDGE * 2))
            img = ImageOps.exif_transpose(img)
            img.thumbnail((MODEL_IMAGE_EDGE, MODEL_IMAGE_EDGE))
            out = io.BytesIO()
            img.convert("RGB").save(out, "JPEG", quality=80)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return MultiModalImage(mime="image/jpeg", data=base64.b64encode(out.getvalue()).decode(), source="upload")


async def _with_files(device_id: str, text: str, ids: Any) -> tuple:
    """跟着这句话交过来的照片、文件(core/file_passing.py 的单号):``(说的话, 模型看的图)``。

    图直接给模型看;每一份都写明存在哪,要改、要转、要再用时找得到。
    """
    from core.file_passing import get_file_passing
    from core.schemas.multimodal import MultiModalContext

    sent = [get_file_passing().get(str(i)) for i in (ids if isinstance(ids, list) else [])]
    here = [t for t in sent if t and t.device_id == device_id and not t.to_device and t.outcome == "done"]
    if not sent:
        return text, None
    lines = [f"附件:{t.saved_as}" for t in here]
    if len(here) < len(sent):
        lines.append(f"(另有 {len(sent) - len(here)} 份没收到)")
    seen = [p for p in [await asyncio.to_thread(_picture, t.saved_as) for t in here] if p is not None]
    return "\n".join([text or JUST_FILES, *lines]), MultiModalContext(images=seen) if seen else None


async def _converse(device_id: str, env: a2a.Envelope, text: str) -> None:
    from core.side_talk import from_message

    b = _bridge(device_id)
    b.talking[env.msg_id] = text
    try:
        text, seen = await _with_files(device_id, text, env.body.get("files"))
        b.talking[env.msg_id] = text
        with from_message(env.msg_id):
            await _answer(b, env, text, seen)
    finally:
        b.talking.pop(env.msg_id, None)


async def _call_off(b: _Bridge, message: str) -> None:
    """手机上按了停止。那一句刚到、还没开始做的话,等它开始了再停。"""
    from core.side_talk import call_off

    while not call_off(message) and message in b.talking:
        await asyncio.sleep(0.1)


async def _let_go(b: _Bridge, message: str) -> None:
    """手机说这一句它自己做。还没动手就让给它,并记进对话主线;已经动手或答完的不回,它照常等到中心的回答。"""
    from core.session_memory_facade import record_session_turn
    from core.side_talk import let_go

    text = b.talking.get(message, "")
    while (given := let_go(message)) is None and message in b.talking:
        await asyncio.sleep(0.02)
    if not given:
        return
    await a2a.send(b.device_id, a2a.Kind.CONVERSATION, {"in_reply_to": message, "taken": True}, session_id=b.session_id)
    note = "(上一句手机自己在做了,不用再派;进度用它的 running_tasks 看,结果做完会交过来)"
    for role, content in (("user", text), ("system", note)):
        await record_session_turn(
            conversation_session_id=_conversation(),
            role=role,
            content=content,
            device_id=b.device_id,
            metadata={"source": BRIDGE_CHAT_SOURCE},
        )


async def _answer(b: _Bridge, env: a2a.Envelope, text: str, seen: Any = None) -> None:
    device_id = b.device_id
    reply, ok = "", False
    conversation = _conversation()
    if _has_to_wait(conversation):
        note_to_device(device_id, "前面那句还在想,想好就轮到你这句。")
    try:
        from core.desktop_presence_runtime import get_desktop_presence_runtime

        result = await get_desktop_presence_runtime().handle_request(
            message=text,
            source=BRIDGE_CHAT_SOURCE,
            device_id=device_id,
            session_id=conversation,
            multimodal_context=seen,
        )
        if result.get("stop_reason") == CALLED_OFF:
            return
        ok, reply = answer_for_device(result)
        if not reply:
            reply = "做完了。" if ok else f"没处理成:{result.get('error') or '原因不明'}"
    except Exception as exc:  # noqa: BLE001 — 回一句失败,不让手机一直等
        logger.warning("phone bridge: conversation failed for %s: %s", device_id, exc, exc_info=True)
        reply = f"没处理成:{exc}"
    await a2a.send(
        device_id,
        a2a.Kind.CONVERSATION,
        {"role": "assistant", "text": reply, "in_reply_to": env.msg_id, "success": ok},
        session_id=b.session_id,
        task_id=env.task_id,
        trace_id=env.trace_id,
    )


async def say_to_device(device_id: str, text: str) -> bool:
    """没人在等的一句(后台做完的事):写进这台手机的对话并提醒;它此刻没连着就等连上补发。返回这会儿送到没有。"""
    b = _bridges.get(device_id)
    if b is None or not b.installed:
        return False
    body = {"role": "assistant", "text": text, "success": True}
    return (await a2a.send(device_id, a2a.Kind.CONVERSATION, body, session_id=b.session_id))[1]


def note_to_device(device_id: str, text: str) -> bool:
    """往装着桥接 Agent 的设备上捎一句话(对话下行,手机上显示成一条回复),比如「这一步已在电脑面板上问你」。

    不等、永不抛出;没有装着的桥接 Agent 就什么都不做(返回 ``False``)。
    """
    b = _bridges.get(device_id)
    if b is None or not getattr(b, "installed", False) or not text:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False

    from core.side_talk import message_now

    body = {"role": "assistant", "text": text, "progress": True, "success": True, "in_reply_to": message_now()}

    async def _send() -> None:
        try:
            await a2a.send(
                device_id,
                a2a.Kind.CONVERSATION,
                body,
                session_id=b.session_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("phone bridge: note to %s not sent: %s", device_id, exc)

    task = loop.create_task(_send())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return True


async def _on_conversation(device_id: str, env: a2a.Envelope) -> None:
    """手机上说的一句话 → 中心智能体的同一个会话 → 回答回到手机。

    一轮对话要几秒到几分钟,在后台跑:这台手机后面的帧(确认、进度、下一句)不必等它。
    ``stop`` 是手机上按了停止:停掉它编号的那一句,别的照做。``take`` 是它编号的那一句手机自己做。
    """
    text, stop, take = (str(env.body.get(k) or "").strip() for k in ("text", "stop", "take"))
    if not (text or stop or take or env.body.get("files")):
        return
    b = _bridge(device_id)
    todo = _call_off(b, stop) if stop else _let_go(b, take) if take else _converse(device_id, env, text)
    task = asyncio.get_running_loop().create_task(todo)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _on_delegate_progress(device_id: str, env: a2a.Envelope) -> None:
    b = _bridge(device_id)
    if env.task_id in b.delegations:
        b.progress.setdefault(env.task_id, []).append(dict(env.body))


async def _on_delegate_result(device_id: str, env: a2a.Envelope) -> None:
    fut = _bridge(device_id).delegations.pop(env.task_id, None)
    if fut is not None and not fut.done():
        fut.set_result(dict(env.body))


async def _on_context_return(device_id: str, env: a2a.Envelope) -> None:
    """手机要关跨设备:交还这段对话的摘要与没做完的事,然后视为卸下桥接 Agent。"""
    if not env.body.get("request"):
        return
    b = _bridge(device_id)
    turns: List[Dict[str, str]] = []
    try:
        from core.session_memory_facade import get_session_context

        for t in get_session_context(_conversation(), max_turns=MAX_RETURN_TURNS) or []:
            if isinstance(t, dict) and t.get("role") != "system":  # 写给中心自己看的备注,人不用看到
                turns.append({"role": str(t.get("role") or ""), "text": str(t.get("content") or "")[:500]})
    except Exception as exc:  # noqa: BLE001
        logger.debug("phone bridge: session context unavailable: %s", exc)
    said = [t["text"] for t in turns if t["role"] == "assistant" and t["text"]]
    summary = said[-1][:300] if said else ""
    open_items = [{"task_id": tid, "kind": "delegate_goal"} for tid in sorted(b.delegations)]
    await a2a.send(
        device_id,
        a2a.Kind.CONTEXT_RETURN,
        {"summary": summary, "open_items": open_items, "turns": turns},
        session_id=b.session_id,
        trace_id=env.trace_id,
    )
    b.installed = False
    b.returned_at = time.time()
    logger.info("phone bridge: context returned to %s", device_id)


# ── 派出去的 Agent 向中心要东西(阶段 5:载体的模型经中心) ───────────────────────


def _portable_messages(raw: Any) -> List[Dict[str, str]]:
    """载体那边推理加行动循环用的消息,换成各家模型都认的形状(不依赖 tool_call_id)。"""
    out: List[Dict[str, str]] = []
    for m in raw if isinstance(raw, list) else []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        content = str(m.get("content") or "")
        if role == "assistant" and m.get("tool_calls_raw"):
            calls = "; ".join(
                f"{c.get('name', '')}({json.dumps(c.get('arguments', {}), ensure_ascii=False)})"
                for c in m["tool_calls_raw"]
                if isinstance(c, dict)
            )
            content = (content + "\n" if content else "") + f"[调用工具] {calls}"
        elif role == "tool":
            role, content = "user", f"[工具 {m.get('name', '')} 的结果] {content}"
        elif role not in ("system", "user", "assistant"):
            role = "user"
        out.append({"role": role, "content": content})
    return out


def _portable_tool_calls(raw: Any) -> Optional[List[Dict[str, Any]]]:
    """模型回的工具调用(OpenAI 形状或扁平形状)→ ``[{name, arguments: dict}]``。"""
    calls = []
    for tc in raw or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = tc.get("name") or fn.get("name") or ""
        args = tc.get("arguments", fn.get("arguments", {}))
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except ValueError:
                args = {}
        if name:
            calls.append({"name": str(name), "arguments": args if isinstance(args, dict) else {}})
    return calls or None


async def _llm_chat_for(device_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    messages = _portable_messages(body.get("messages"))
    if not messages:
        return {"success": False, "error": "需要 messages"}
    if sum(len(m["content"]) for m in messages) > MAX_LLM_CHARS:
        return {"success": False, "error": f"带上来的对话太长(上限 {MAX_LLM_CHARS} 字)"}
    tools = body.get("tools") if isinstance(body.get("tools"), list) else None
    try:
        from core.multi_llm_router import get_llm_router

        resp = await get_llm_router().chat(messages=messages, tools=tools or None)
    except Exception as exc:  # noqa: BLE001 — 模型调不通作为结果回给载体
        logger.info("bridge: llm.chat for %s failed: %s", device_id, exc)
        return {"success": False, "error": str(exc)}
    if getattr(resp, "provider", "") == "none":
        # 路由一个模型都调不通时不抛异常,回一句说明(给人看的降级);对载体那是失败,不是答案 ——
        # 当成答案的话,载体会把「还没有可用的 AI 服务」当作做完了的总结报回来(真后端实测查出)
        return {"success": False, "error": str(getattr(resp, "content", "") or "中心没有可用的模型")}
    return {
        "success": True,
        "content": str(getattr(resp, "content", "") or ""),
        "tool_calls": _portable_tool_calls(getattr(resp, "tool_calls", None)),
    }


async def _hand_to_another(b: _Bridge, body: Dict[str, Any]) -> Dict[str, Any]:
    """这台设备上的 Agent 把自己这件事里的一段,交给另一台设备上的 Agent;等到结果再回给它接着做。"""
    from core.device_boundaries import _name
    from core.proxy_relay import get_proxy_relay

    others = {d: _name(d) for d, o in _bridges.items() if o.installed and d != b.device_id}
    wanted = str(body.get("target") or "").strip()
    target = wanted if wanted in others else next((d for d, n in others.items() if n == wanted), "")
    if not target:
        there = "、".join(others.values())
        return {"success": False, "error": f"现在能接活的设备:{there}" if there else "现在没有别的设备能接活,自己做"}
    left = max(b.until.values(), default=time.monotonic() + DEFAULT_DELEGATE_TIMEOUT_S) - time.monotonic() - 10
    if left < 10:
        return {"success": False, "error": "这件事剩的时间不够再交给别的设备了,把已经做到的报回去"}
    manifest = {**(body.get("manifest") or {}), "timeout_seconds": left}  # 对方要赶在这边到点之前做完
    done = await get_proxy_relay().relay_agent_manifest(b.device_id, target, manifest)
    if done.error:
        return {"success": False, "error": f"「{others[target]}」:{done.error}"}
    return {"success": True, "from": others[target], "summary": str(done.reply_payload.get("summary") or "")}


async def _answer_tool_call(device_id: str, env: a2a.Envelope) -> None:
    b = _bridge(device_id)
    tool = str(env.body.get("tool") or "")
    if not b.installed:
        res: Dict[str, Any] = {"success": False, "error": "这台设备上没有装桥接 Agent"}
    elif tool == "llm.chat":
        res = await _llm_chat_for(device_id, env.body)
    elif tool == "agent.relay":
        res = await _hand_to_another(b, env.body)
    else:
        res = {"success": False, "error": f"中心不提供 {tool!r}(可用:llm.chat、agent.relay)"}
    await a2a.send(
        device_id,
        a2a.Kind.TOOL_RESULT,
        {"call_id": str(env.body.get("call_id") or env.msg_id), **res},
        session_id=b.session_id,
        task_id=env.task_id,
        trace_id=env.trace_id,
    )


async def _on_tool_call(device_id: str, env: a2a.Envelope) -> None:
    """派出去的 Agent 调中心的能力(``llm.chat`` 问模型,``agent.relay`` 把一段活交给另一台设备)。在后台答,不挡这台设备后面的帧。"""
    task = asyncio.get_running_loop().create_task(_answer_tool_call(device_id, env))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


a2a.register_handler(a2a.Kind.AGENT_INSTALLED, _on_installed)
a2a.register_handler(a2a.Kind.CONTEXT_HANDOFF, _on_context_handoff)
a2a.register_handler(a2a.Kind.CONVERSATION, _on_conversation)
a2a.register_handler(a2a.Kind.DELEGATE_PROGRESS, _on_delegate_progress)
a2a.register_handler(a2a.Kind.DELEGATE_RESULT, _on_delegate_result)
a2a.register_handler(a2a.Kind.CONTEXT_RETURN, _on_context_return)
a2a.register_handler(a2a.Kind.TOOL_CALL, _on_tool_call)


# ── 中心要手机做一整段事 ──────────────────────────────────────────────────────


async def delegate(
    device_id: str,
    goal: str,
    *,
    constraints: Optional[List[str]] = None,
    timeout: float = DEFAULT_DELEGATE_TIMEOUT_S,
    session_id: str = "",
    steps: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """把一整段目标交给装了桥接 Agent 的设备(手机本地循环、载体),等它的结果。

    ``steps``(``[{action, params}]``)给了就照这串动作按顺序做,不用对方的模型;不给就由对方自己规划。
    """
    from core.device_onboarding.device_card import record_dispatch, record_result

    goal = (goal or "").strip()
    if not goal and not steps:
        return {"success": False, "error": "需要 goal(或 steps)"}
    await _settle(device_id)
    if not _can_take_agent(device_id):
        return {
            "success": False,
            "error": f"「{device_id}」不能接整段目标(看设备卡的 can_take_agent),改用 devices__invoke",
        }
    b = _bridge(device_id)
    if not b.installed:
        return {
            "success": False,
            "error": f"「{device_id}」上还没有桥接 Agent(没连着,或 App 版本太旧);单个动作可用 devices__invoke",
        }
    timeout = max(5.0, min(float(timeout or DEFAULT_DELEGATE_TIMEOUT_S), MAX_DELEGATE_TIMEOUT_S))
    task_id = f"dlg_{uuid.uuid4().hex[:12]}"
    fut: "asyncio.Future[Dict[str, Any]]" = asyncio.get_running_loop().create_future()
    b.delegations[task_id] = fut
    b.until[task_id] = time.monotonic() + timeout
    graph_task = record_dispatch(device_id, "delegate_goal", session_id, title=goal)
    _env, sent = await a2a.send(
        device_id,
        a2a.Kind.DELEGATE_GOAL,
        {
            "goal": goal,
            "constraints": [str(c) for c in (constraints or [])],
            **({"steps": [s for s in steps if isinstance(s, dict)]} if steps else {}),
        },
        session_id=b.session_id,
        task_id=task_id,
    )
    try:
        result = await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        b.delegations.pop(task_id, None)
        record_result(graph_task, False, error="timeout")
        hint = "" if sent else "(设备此刻没连着,连上后会补发)"
        return {
            "success": False,
            "task_id": task_id,
            "error": f"{timeout:.0f} 秒内没有结果{hint}",
            "progress": b.progress.pop(task_id, []),
        }
    finally:
        b.until.pop(task_id, None)
    ok = bool(result.get("success"))
    record_result(graph_task, ok, summary=str(result.get("summary") or ""), error=str(result.get("error") or ""))
    return {**result, "success": ok, "task_id": task_id, "progress": b.progress.pop(task_id, [])}
