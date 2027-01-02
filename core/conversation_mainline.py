"""core.conversation_mainline —— 面板上那条上下文，是哪一条会话

声字同文
--------
它说出口的每一句话，同时就在那份上下文里：面板开着，字跟着声音出来；面板关了，
字也一句不少 —— 再打开时，从后端把**同一条会话**读回来，前后都齐。

面板只是这份上下文的一个视图，不是它的存储。所以「说话的地方」和「面板显示的
地方」必须是同一条会话。此前不是：

* 语音回合固定记进 ``session_id="voice"``（``launcher/services.py`` 的适配器）；
* 双工每开一次就自建一条 ``duplex-<时间戳>``（``DuplexPresenceBridge`` 的缺省）；
* 自发开口（自发注意力的 SPEAK）一句都不进会话历史，只进工作记忆的滚动日志；
* 面板只读它自己本地记着的那一条。

四处各记各的 —— 每一处都「记下了」，合起来却不是一份上下文：面板重开之后，
用嘴说过的、它自己开口说过的，都不在那里；而文字对话时模型拿到的上下文里，
也没有刚才语音里说过的话。

判据只有一份
------------
当前对话主线 = 最近活跃的那条**真实对话**，即
:meth:`core.session_manager.SessionManager.get_primary_session_id` 的定义
（排除 ambient/control/worker 等系统桶）。自发委托早就按它续主线
（``core.ambient_attention_loop._delegate``）；这里把同一条判据交给其余几处，
而不是各写一份「我觉得该记到哪儿」。

一份上下文，几扇窗口
--------------------
电脑面板、手机、手表、别的能说话的设备，都是同一个中心智能体的窗口：在哪扇窗口说的话，
都进这条主线（:func:`window_conversation_id`）—— 在电脑上说过的，手机上接着问；手机上说的，
电脑上接着做。几扇窗口同时说话时，同一条会话按先来后到一轮一轮做
（``core/session_execution_lane.py``），上下文不会交错。

共用的只有上下文。**表达**仍旧各归各的：设备上说的话不进电脑三态、不在电脑上念，
回答只回到说话的那扇窗口（``core/presence_line.py``）。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("Galaxy.ConversationMainline")

#: 一扇窗口一次最多取主线上最近几句、每句最多多长。小屏幕翻不了更多,整段代码也没法在表上看。
RECENT_LINES = 30
RECENT_LINE_CHARS = 2000

#: 对话的属主。这是一个人的智能体：没有明说是哪个用户的，都是他，不论话是从哪台设备说的。
#:
#: 属主决定落在哪套记忆里（``core/memory_thread.py`` 的「按人划根」）。原来按设备另记
#: （``device::<设备号>``），手机、手表各成一套记忆；字面值沿用 ``device::default``，
#: 是因为已经落盘的主线都记在它名下。
DEFAULT_MAINLINE_OWNER = "device::default"


def conversation_owner(user_id: str = "") -> str:
    """一条对话记在谁名下：明说了用户就是那个用户，否则就是这台智能体的主人。"""
    uid = str(user_id or "").strip()
    return DEFAULT_MAINLINE_OWNER if uid in ("", "default") else uid


#: 带着这些前缀的会话是智能体自己或某条机器通道的旁支（自发工作、控制、心跳、看屏幕、通话里交办的事），
#: 不是人和它的对话，不能被选成主线。
SIDE_SESSION_PREFIXES = (
    "ambient",
    "control",
    "worker",
    "session::",
    "heartbeat_",
    "active_perception",
    "vision_sampler_",
    "android_vision_",
    "voice_duplex:",
    "device_call:",
    "outside:",
)


def session_is_a_conversation(session_id: str, session: Any) -> bool:
    """这条会话是不是人和智能体的**对话** —— 主线只在这样的会话里选。

    设备上说的话现在直接进主线，所以由设备自己另起的会话（``metadata["origin_device"]`` 是别的设备）
    只剩两种：机器通道的旁支，和改成共用上下文之前留下的旧设备会话。都不当主线，除非电脑也进过它。
    """
    if str(session_id).startswith(SIDE_SESSION_PREFIXES):
        return False
    from core.presence_line import is_local_body

    meta = getattr(session, "metadata", None) or {}
    origin = meta.get("origin_device") if isinstance(meta, dict) else None
    if origin is None or is_local_body(origin):
        return True
    return any(is_local_body(d) for d in (getattr(session, "devices", None) or []) if d)


def window_conversation_id(session_id: str = "") -> str:
    """任何一扇窗口（手机、手表、平板……）说的话归哪条对话：对话主线。

    设备带来的 ``session_id`` 指着一条**主线上选得到的对话**（人在设备上点开的某一条，或已认领进来的
    本地会话）时照它；是设备自己编的号、或老版本留下的设备会话，一律归主线 —— 号是设备的事，
    上下文只有一份。
    """
    try:
        from core.session_manager import get_session_manager

        sm = get_session_manager()
        sid = sm.resolve_session_alias(str(session_id or ""))
        session = sm.get_session(sid) if sid else None
        if session is not None and session_is_a_conversation(sid, session):
            return sid
    except Exception as exc:  # noqa: BLE001 — 认不出就归主线
        logger.debug("设备带来的会话号认不出(归主线): %s", exc)
    return mainline_session_id(create=True) or str(session_id or "")


def mainline_session_id(*, create: bool = False) -> str:
    """当前对话主线的会话 id。

    Args:
        create: 还没有任何真实对话时，是否就地开一条。自发开口这类「它先说话」的
            场合要传 ``True`` —— 否则它说的第一句话无处可记，面板重开就没了。

    Returns:
        会话 id；拿不到（会话管理器不可用、或没有且不创建）时返回空串 —— 调用方
        据此退回自己原来的行为，而不是凭空编一个。
    """
    try:
        from core.session_manager import get_session_manager

        sm = get_session_manager()
        sid = sm.get_primary_session_id() or ""
        if sid or not create:
            return sid
        # 主人名下最近那条可能是旁支(设备另起的、自发工作的):接着用它,话就落在主线看不见的地方
        return sm.get_or_create_session_sync(DEFAULT_MAINLINE_OWNER, "", usable=session_is_a_conversation).id
    except Exception as exc:  # noqa: BLE001 — 找不到主线不该拖垮说话
        logger.debug("对话主线解析失败(调用方退回原行为): %s", exc)
        return ""


def recent_lines(limit: int = RECENT_LINES) -> list:
    """主线上最近几句人和智能体说的话,给屏幕上画对话的窗口用(手表的会话页)。旧的在前。

    ``id`` 对同一句话永远不变(第几条是从会话开头数的,历史截短过也不变),窗口靠它去重;边说边核改过的
    句子还是同一个 ``id``,换成改过的文字。``device_id`` 是在哪台设备上说的,空 = 电脑。
    ``in_reply_to`` 是回答对着设备上的哪一句(设备自己给那句编的号)—— 后台在做着事时,
    紧跟在提问后面的不一定就是它的回答。
    """
    from core.session_manager import get_session_manager

    session = get_session_manager().get_session(mainline_session_id())
    if session is None:
        return []
    spoken = [
        {
            "id": f"{session.id}:{number}",
            "role": m.role,
            "text": m.content if len(m.content) <= RECENT_LINE_CHARS else m.content[: RECENT_LINE_CHARS - 1] + "…",
            "ts_ms": int(m.timestamp * 1000),
            "device_id": m.device_id or "",
            "in_reply_to": str(m.metadata.get("in_reply_to") or ""),
        }
        for number, m in enumerate(session.history, start=session.trimmed)
        if m.role in ("user", "assistant") and isinstance(m.content, str) and m.content.strip()
    ]
    return spoken[-max(1, min(int(limit), RECENT_LINES)) :]
