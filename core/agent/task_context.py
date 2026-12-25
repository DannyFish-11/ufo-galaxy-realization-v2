"""派任务时一起交过去的背景:人格、工作规范、这段对话前面说过什么。

单个 Agent、团队、分形三条路共用一份。此前三处各拼各的,而且都漏了前文 —— 「把刚才那条改短一点」到了
任务这条路上,模型根本看不到「刚才那条」;又都把整张工具表抄进了提示词(工具本来就单独传给模型,抄一遍
白占一万五千字)。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

logger = logging.getLogger("Galaxy.TaskContext")

#: 前文在任务背景里的键名。任务背景会整个 json.dumps 给模型看,键名要自己说得清。
EARLIER_KEY = "earlier_in_this_conversation"
MAX_TURNS = 10
MAX_CHARS_PER_TURN = 800

_WHO = {"user": "用户", "assistant": "你"}


def earlier_turns(session_id: str, *, max_turns: int = MAX_TURNS) -> List[str]:
    """这个会话最近几轮说过的话,旧的在前。读不到就是空的,不拦任务。"""
    if not session_id:
        return []
    try:
        from core.session_memory_facade import get_session_context

        turns = get_session_context(session_id, max_turns=max_turns) or []
    except Exception as exc:  # noqa: BLE001 — 读不到前文照样办这件事
        logger.warning("任务带不上前文: %s", exc)
        return []
    said = []
    for turn in turns:
        who, text = _WHO.get(str(turn.get("role"))), str(turn.get("content") or "").strip()
        if who and turn.get("pictures_sent"):
            text = f"{text[:MAX_CHARS_PER_TURN]} [附图 {turn['pictures_sent']} 张]"
        if who and text:
            said.append(f"{who}:{text[:MAX_CHARS_PER_TURN]}{'……' if len(text) > MAX_CHARS_PER_TURN else ''}")
    return said


def task_context(*, soul: str = "", agents_policy: str = "", session_id: str = "") -> Dict[str, Any]:
    context: Dict[str, Any] = {"soul": soul, "agents_policy": agents_policy, "session_id": session_id}
    said = earlier_turns(session_id)
    if said:
        context[EARLIER_KEY] = said
    return context
