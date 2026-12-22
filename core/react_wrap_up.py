"""core/react_wrap_up.py —— 主循环没自然说完就停了(轮数用完 / 时间到)时,给人一句交代。

此前停在「模型还想调工具」的那一轮:那条消息的正文是空的,循环把它原样当成最终回答,
于是人看到的是 ``success: true`` 加一段空白 —— 手机已经点了几下、文件已经改了几个,一个字没说。

这里请模型凭已经发生的事收个尾(只说话,不再做事);它也说不出来,就照实列做过的几步。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.human_wait import run_within

logger = logging.getLogger(__name__)

#: 收尾这一次生成最多等多久
WRAP_UP_S = 30.0

_ASK = (
    "[系统] {why},不能再调用工具了。请只根据上面真实的工具结果,直接告诉用户:"
    "已经做成了什么、还差什么没做、要不要接着做。没做完就说没做完,不要编。"
)


def _pair_every_tool_call(messages: List[Dict[str, Any]]) -> None:
    """时间到的那一刻可能正有调用没拿到结果:补上配对的 tool 消息,否则下一次生成会被厂商拒绝。"""
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    for i in range(len(messages) - 1, -1, -1):
        calls = messages[i].get("tool_calls") if messages[i].get("role") == "assistant" else None
        if not calls:
            continue
        for call in calls:
            if call.get("id") and call["id"] not in answered:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": "[系统] 时间到了,没等到这次调用的结果:它可能做了,也可能没做",
                    }
                )
        return


def ask_to_wrap_up(messages: List[Dict[str, Any]], why: str) -> None:
    """往对话里加一句「别再做事了,把做成的和没做成的说清楚」。"""
    _pair_every_tool_call(messages)
    messages.append({"role": "user", "content": _ASK.format(why=why)})


def plain_account(records: Sequence[Any], why: str) -> str:
    """模型说不出收尾的话时,照实列做过的几步。"""
    lines = [f"- {r.tool_name}:{'做成了' if r.error is None else '没做成 —— ' + str(r.error)[:120]}" for r in records]
    done = "\n".join(lines[-8:])
    return f"这件事还没做完({why})。" + (f"到目前为止做过这些:\n{done}" if done else "还没有一步做完。")


async def wrap_up(
    router: Any,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    records: Sequence[Any],
    *,
    task_type: Optional[str] = None,
    stream: Any = None,
    ran_out: bool = False,
) -> Tuple[str, int]:
    """返回(给人的话, 用掉的 token)。永不抛出,永不返回空串。"""
    why = "这一轮的时间用完了" if ran_out else "这一轮能走的步数用完了"
    ask_to_wrap_up(messages, why)
    try:
        if stream is not None and getattr(stream, "chars", 0):
            stream.reset()
        # 工具定义照带:有的厂商见到历史里有工具调用、请求里却没有 tools 会直接拒绝。它再要调也不执行。
        reply = await run_within(
            router.chat_with_tools(
                messages=messages,
                tools=tools or None,
                task_type=task_type,
                max_tokens=800,
                **({"stream": stream} if stream is not None else {}),
            ),
            WRAP_UP_S,
        )
        text = (reply.content or "").strip()
        tokens = int(reply.input_tokens or 0) + int(reply.output_tokens or 0)
        if text and not reply.tool_calls:
            return text, tokens
        return plain_account(records, why), tokens
    except Exception as exc:  # noqa: BLE001 — 收尾说不出来就照实列
        logger.warning("收尾的那一次生成没成: %s", exc)
        return plain_account(records, why), 0


__all__ = ["WRAP_UP_S", "ask_to_wrap_up", "plain_account", "wrap_up"]
