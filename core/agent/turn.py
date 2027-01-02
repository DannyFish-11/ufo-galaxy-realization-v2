"""一轮对话发给模型的消息长什么样 —— 聊天和办事同一种,只此一处拼。

    [system]      固定不变的一段:你是谁 + 怎么做事 + 对方写的偏好 + 长期笔记
    [user/assistant …]  这段对话前面真实说过的话(core.session_memory_facade 给的)
    [user]        这一轮的话;后面跟一小段「此刻」:时间、在用的窗口、画面说明、各设备自己报的状态、搁着的事、相关的旧记录

为什么会变的东西都放在最后:云端按**前缀**算缓存,前面一个字不同,后面全部重算重计价。时间、检索结果这些每轮都变,
放在系统提示里等于每一轮都不命中 —— 又慢又贵。放在最后,系统提示、工具表和历史逐字不变,新增的只有末尾。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

#: 任务字典里装「这一轮的完整消息」的键。有它,执行者就原样发,不再把任务打包成一段 JSON。
CONVERSATION_KEY = "__conversation__"

_WEEKDAYS = "一二三四五六日"


def system_text(*, soul: str = "", agents_policy: str = "", user_policy: str = "", notes: str = "") -> str:
    from core.genome import system_prompt

    parts = [system_prompt(), soul, agents_policy, user_policy, notes]
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def standing_head() -> Dict[str, Any]:
    """下一轮的系统提示:不等人开口也知道它长什么样(:func:`core.local_window.read_ahead` 用)。"""
    from core.agent.policy_loader import get_agents, get_soul, get_user
    from core.cognitive.long_term_memory import get_long_term_memory
    from core.session_memory_facade import NOTES_HEADING

    notes = get_long_term_memory().as_prompt()
    context = [{"role": "system", "content": f"{NOTES_HEADING}\n{notes}"}] if notes else []
    return build_turn("", context, soul=get_soul(), agents_policy=get_agents(), user_policy=get_user())[0]


def _split(context: Optional[List[Dict[str, Any]]]) -> Tuple[str, List[Dict[str, Any]], List[str]]:
    """把上下文分成:长期笔记、说过的话、这一轮附带的别的说明。"""
    from core.agent.multimodal_messages import build_user_message_content
    from core.schemas.multimodal import MultiModalContext
    from core.session_memory_facade import NOTES_HEADING, SELF_STARTED

    notes, said, extra = "", [], []
    for item in context or []:
        role, text = str(item.get("role") or ""), item.get("content")
        if not text and not item.get("pictures"):  # 只发了图没写字的那句也算说过
            continue
        if role in ("user", "assistant"):
            if item.get("pictures"):  # 前面几句发来的图留在它原来的那句话上
                text = build_user_message_content(text, MultiModalContext(images=item["pictures"]))
            said.append({"role": role, "content": text})
        elif str(text).startswith(NOTES_HEADING):
            notes = str(text)
        elif str(text).startswith(SELF_STARTED):  # 没人吩咐、它自己去做的那一轮:留在原来的位置,结果就在下一条
            said.append({"role": "assistant", "content": str(text)})
        else:
            extra.append(str(text))
    return notes, said, extra


#: 有一句没回成(超时、断网、被叫停)时,历史里它的回答那个位置放这句。空着的话两句用户的话连在一起,
#: 有的本地模型(对话模板要求一人一句)不收这种历史。
UNANSWERED = "(这一句当时没回成。)"
#: 反过来:注意力循环自己开的口、自己去做的事,前面没有人说话。同样的模型同样不收。
UNPROMPTED = "(这时没人说话,下面是你自己开的口。)"


def _with_gaps_marked(said: List[Dict[str, Any]], words: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    before = "assistant"
    for item, after in zip(said, [*said[1:], {"role": "user", "content": words}]):
        if item["role"] == before == "assistant":
            out.append({"role": "user", "content": UNPROMPTED})
        out.append(item)
        before = item["role"]
        if item["role"] == after["role"] == "user" and item["content"] != after["content"]:
            out.append({"role": "assistant", "content": UNANSWERED})
            before = "assistant"
    return out


def _split_annotations(message: str) -> Tuple[str, str]:
    """用户说的话,和机器追加在后面的画面说明(``[Multimodal context: …]``)。策略注解是给程序看的,不给模型。"""
    from core.anticipatory_context import _MACHINE_ANNOTATION_RE, strip_appended_annotations

    said = strip_appended_annotations(message)
    seen = _MACHINE_ANNOTATION_RE.search(message[len(said) :])
    note = re.sub(r",?\s*device=[^\s,\]]+", "", seen.group(0)) if seen else ""  # 设备另有一行说名字
    return said, note if re.search(r"context:\s*\S+[^\]]", note) else ""


def _window_name(device_id: str) -> str:
    if not device_id:
        return ""
    try:
        from core.unified.device_manager import get_unified_device_manager

        device = get_unified_device_manager().get_device(device_id)
        return str(getattr(device, "device_name", "") or "") if device else ""
    except Exception:  # noqa: BLE001 — 说不出名字就不说
        return ""


def right_now(*, device_id: str = "", seen: str = "", extra: Optional[List[str]] = None) -> str:
    now = datetime.now().astimezone()
    # 写「现在是」不写「时间:」:问图上的「变更时间」而图已经没了,真模型会把这一行抄过去当答案。
    lines = [f"现在是 {now:%Y-%m-%d} 星期{_WEEKDAYS[now.weekday()]} {now:%H:%M} (UTC{now:%z})"]
    window = _window_name(device_id)
    if window:
        lines.append(f"对方在用的窗口: {window}")
    if seen:
        lines.append(re.sub(r"\s+", " ", seen))
    lines.extend(e.strip() for e in extra or [] if e and e.strip())
    return "<此刻 (系统附的,不是对方说的)>\n" + "\n".join(lines) + "\n</此刻>"


def build_turn(
    message: str,
    context: Optional[List[Dict[str, Any]]] = None,
    *,
    multimodal_context: Any = None,
    device_id: str = "",
    soul: str = "",
    agents_policy: str = "",
    user_policy: str = "",
) -> List[Dict[str, Any]]:
    """这一轮要发的完整消息。"""
    from core.agent.multimodal_messages import build_user_message_content
    from core.device_state import reported
    from core.side_talk import notes_now

    notes, said, extra = _split(context)
    words, seen = _split_annotations(message)
    said = _with_gaps_marked(said, words)
    system = system_text(soul=soul, agents_policy=agents_policy, user_policy=user_policy, notes=notes)
    tail = right_now(device_id=device_id, seen=seen, extra=[*reported(), *extra, *notes_now()])
    return [
        {"role": "system", "content": system},
        *said,
        {"role": "user", "content": build_user_message_content(f"{words}\n\n{tail}", multimodal_context)},
    ]


__all__ = ["CONVERSATION_KEY", "build_turn", "right_now", "standing_head", "system_text"]
