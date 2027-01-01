"""本地模型(Ollama)的窗口:开多大、装不下怎么收、闲着的时候先把开头读好。

没有显卡的机器上,本地模型慢在**读**,不在写。真 Ollama、4 核、1.5B 大小的模型量过:每句话前面那段固定的东西
(你是谁 + 怎么做事 + 工具表)约 5400 token,读一遍 30 秒;读过的再用不到 1 秒。所以快慢只看读过的还在不在。
它会在三种时候作废,都在这里管:

* **窗口大小变了** —— 哪怕差 1,Ollama 也把整个模型卸掉重装(``server/sched.go`` 的 ``reloadReason``)。
  一个型号在这次运行里只定一次(:func:`size_for`),预热、说话、节点用同一个数;
* **窗口满了** —— Ollama 每轮从最前面删几句,后面读过的全部对不上:同一台机器上 25–70 秒一句,句句如此。
  所以在送出去之前自己收(:func:`fit`),一次收到一半,之后很多轮的开头不变;
* **开头变了**(刚记住一件事、刚连上新工具)—— 趁没人说话先读好(:func:`read_ahead`)。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("Galaxy.LocalWindow")

ENV = "GALAXY_OLLAMA_NUM_CTX"
#: 再小就装不下固定开头和几句话。也是 ``.env.example`` 以前替人写进 ``.env`` 的那个数:不是人挑的,当没写。
SMALLEST = 8192

_sizes: Dict[str, int] = {}
_scale: Dict[str, float] = {}  # 型号 → 真实 token 数 ÷ 估的数,每次回答后校一次
_starts: "OrderedDict[str, None]" = OrderedDict()  # 收过的历史是从哪一句开始的
_STARTS_MAX = 64
_read: Dict[str, str] = {}  # 型号 → 提前读过的那份开头
_reading: Optional["asyncio.Task[None]"] = None

_WIDE = re.compile(r"[\u3000-\u9fff\uac00-\ud7af\uff00-\uffef]")


def keep_alive() -> Any:
    """常驻多久:-1 = 不卸。纯数字要转成数,裸 "-1" 没有时长单位 Ollama 不认。"""
    raw = os.environ.get("GALAXY_OLLAMA_KEEP_ALIVE", "-1")
    try:
        return int(raw)
    except ValueError:
        return raw


def size_for(model: str) -> int:
    """这个型号的窗口开多大(token);0 = 不传,用模型自己的。人填过的照办。"""
    from core.derived_env import export, is_exported

    raw = os.environ.get(ENV, "").strip()
    if raw.isdigit() and int(raw) != SMALLEST and not is_exported(ENV):
        return int(raw)
    if model not in _sizes:
        try:
            from core.compute_scheduler import get_compute_scheduler

            n, why = get_compute_scheduler().context_budget_for(model)
        except Exception as exc:  # noqa: BLE001 — 算不出来就用最小的那个
            n, why = SMALLEST, f"算不出来: {exc}"
        _sizes[model] = max(SMALLEST, n)
        logger.info("本地模型 %s 的窗口定为 %d(%s)", model, _sizes[model], why)
        if not is_exported(ENV):
            export(ENV, str(_sizes[model]))  # 节点是另外的进程,跟着用同一个数
    return _sizes[model]


def ollama_options(model: str, temperature: float, max_tokens: int) -> Dict[str, Any]:
    """别处自己去问 Ollama 时带的参数:窗口与说话时同一个。"""
    size = size_for(model)
    return {"temperature": temperature, "num_predict": max_tokens, **({"num_ctx": size} if size else {})}


def _guess(text: str) -> float:
    wide = len(_WIDE.findall(text))
    return wide * 0.7 + (len(text) - wide) * 0.27


def _cost(message: Dict[str, Any]) -> float:
    from core.context_compaction import PICTURE_TOKENS, _pictures_in
    from core.modality import text_of

    content = message.get("content")
    text = text_of(content) if isinstance(content, list) else str(content or "")
    calls = message.get("tool_calls")
    return (
        _guess(text)
        + (_guess(json.dumps(calls, ensure_ascii=False)) if calls else 0)
        + _pictures_in(content) * PICTURE_TOKENS
        + 6
    )


def _tools_cost(tools: Any) -> float:
    return _guess(json.dumps(tools, ensure_ascii=False)) if tools else 0.0


def learn(model: str, messages: List[Dict[str, Any]], tools: Any, tokens: Any) -> None:
    """Ollama 说这一次实际读了多少 token,拿来校准估法。"""
    if any(m.get("images") for m in messages):
        return  # 图折多少 token 各型号不同,混在一起校不准
    guess = sum(map(_cost, messages)) + _tools_cost(tools)
    if isinstance(tokens, (int, float)) and tokens > 500 and guess > 500:
        _scale[model] = min(2.0, max(0.5, tokens / guess))


def _mark(messages: List[Dict[str, Any]], i: int) -> str:
    """认得出「从这一句开始」:这一句和它的回答。只看这一句的话,两个「好的」分不开。"""
    pair = [str(m.get("content")) for m in messages[i : i + 2]]
    return hashlib.sha1("\0".join(pair).encode("utf-8", "replace")).hexdigest()


def fit(model: str, messages: List[Dict[str, Any]], tools: Any, size: int) -> Tuple[List[Dict[str, Any]], int]:
    """收到装得下为止。返回 ``(消息, 还剩多少 token 给回答)``;``size`` 为 0 不收。

    只丢最早的整轮,开头的系统提示和这一轮的话不动。丢到剩一半,下一次从同一句开始:每轮只丢一点的话,
    读过的每轮都作废。
    """
    if size <= 0 or not messages:
        return messages, 0
    from core.context_trim import reply_headroom_tokens

    scale = _scale.get(model, 1.0)
    costs = [_cost(m) * scale for m in messages]
    head = next((i for i, m in enumerate(messages) if m.get("role") != "system"), len(messages))
    now = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=head)
    fixed = sum(costs[:head]) + sum(costs[now:]) + _tools_cost(tools) * scale
    room = size - min(reply_headroom_tokens(), size // 4) - fixed

    turns = [i for i in range(head, now) if messages[i].get("role") == "user"]
    start = next((i for i in reversed(turns) if _mark(messages, i) in _starts), head)
    if sum(costs[start:now]) > room:
        start = next((i for i in turns if i > start and sum(costs[i:now]) <= room / 2), now)
        if start < now:
            _starts[_mark(messages, start)] = None
            while len(_starts) > _STARTS_MAX:
                _starts.popitem(last=False)
        logger.info("本地模型的窗口满了,这段对话从第 %d 条往后带", start - head + 1)
    kept = messages if start == head else [*messages[:head], *messages[start:]]
    return kept, int(size - fixed - sum(costs[start:now]))


async def read_ahead() -> None:
    """下一句话的固定开头还没读过的话,现在读。轮不到本地模型说话时什么都不做。"""
    from core.agent.toolbox import Toolbox
    from core.agent.turn import standing_head
    from core.conversation_mainline import mainline_session_id
    from core.llm_adapters import OllamaAdapter
    from core.llm_types import TaskType
    from core.multi_llm_router import get_llm_router
    from core.openclawd import get_openclawd

    router = get_llm_router()
    for _ in range(3):  # 读的这几十秒里工具又连上了几个:再读一次
        choice = router.route(TaskType.FAST_RESPONSE)
        adapter = router.adapters.get(choice.provider)
        if not isinstance(adapter, OllamaAdapter):
            return
        tools = Toolbox(get_openclawd()._collect_tools(), mainline_session_id()).tools
        model = router._model_whose_tools_work(choice.provider, choice.model, tools)
        head = router._inject_identity_to_messages([await asyncio.to_thread(standing_head)])
        what = hashlib.sha1(json.dumps([head, tools], ensure_ascii=False).encode("utf-8", "replace")).hexdigest()
        if _read.get(model) == what:
            return
        # 只要它读,不要它答
        got = await adapter.chat([*head, {"role": "user", "content": "."}], model=model, tools=tools, max_tokens=1)
        _read[model] = what
        logger.info("本地模型 %s 先把开头读好了:%s token,%.1f 秒", model, got.input_tokens, got.latency_ms / 1000)


def read_ahead_soon() -> None:
    """放在后台读;正在读就不再开一个。"""
    global _reading
    if _reading is not None and not _reading.done():
        return

    async def _quietly() -> None:
        try:
            await read_ahead()
        except Exception as exc:  # noqa: BLE001 — 没提前读成,下一句自己读,只是慢
            logger.info("本地模型没能提前读好开头: %s", exc)

    _reading = asyncio.get_running_loop().create_task(_quietly())


__all__ = [
    "ENV",
    "SMALLEST",
    "fit",
    "keep_alive",
    "learn",
    "ollama_options",
    "read_ahead",
    "read_ahead_soon",
    "size_for",
]
