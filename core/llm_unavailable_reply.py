"""core/llm_unavailable_reply.py — 一个模型都调不通时，回给用户的那句话。

``MultiLLMRouter.chat`` 在所有候选都失败后不抛异常，而是回一条说明（优雅降级）。
那句话原来只有一种写法：「所有 AI 服务暂时不可用（已尝试: …）」。可是有几种完全不同的情况：

* **试过、都失败了**：有配置好的提供商，但调用出错、被断路器拦下。这时列出试过哪些是有用的。
* **云端都断了**：照实说原因，再给他另一条路 —— 设置里的「只用本地模型」。他说的那件事由 ``core/side_talk.py`` 留着、
  通了接着办，那句话由它加。
* **开着「只用本地模型」**：话不往云端说，只说本地的没起来。
* **一个都没试**：没有任何可用的提供商 —— 没填 API Key，也没有本地模型。这时原来那句话会变成
  「（已尝试: ）」，括号里什么都没有，用户看不出到底缺什么。干净环境第一次启动就是这种情况。

几种情况分开说，都直接告诉用户该怎么办。

「一个都没配」是一种**状态**，不是每次调用都出了错：真跑里一条对话消息要路由七八次（意图、正文、
记忆摘要……），原先每次都记一条 ERROR「没有可用的 LLM 提供商」+「所有提供商调用失败: []」，两分钟
几十条，还会上控制台。现在这件事每 10 分钟说一次（WARNING，``note_nothing_configured``），中间只记 debug。
"""

from __future__ import annotations

import logging
import time
from typing import Mapping, Sequence

logger = logging.getLogger(__name__)

#: 「一个都没配」多久提醒一次。
NOTHING_CONFIGURED_REMIND_S = 600.0
_last_noted = [0.0]


def note_nothing_configured() -> None:
    """没有任何可用的提供商 —— 每 ``NOTHING_CONFIGURED_REMIND_S`` 秒说一次，其余记 debug。"""
    now = time.monotonic()
    if _last_noted[0] and now - _last_noted[0] < NOTHING_CONFIGURED_REMIND_S:
        logger.debug("没有可用的 LLM 提供商(已提醒过)")
        return
    _last_noted[0] = now
    logger.warning("没有可用的 LLM 提供商:没填任何 API Key,也没有本地模型(面板「全部设置」里填一个 Key 或启动 Ollama)")


NOTHING_CONFIGURED_REPLY = (
    "还没有可用的 AI 服务：没有配置任何 API Key，也没有检测到本地模型。"
    "请在面板「全部设置」里填一个 API Key，或者启动 Ollama 并拉取模型，然后再试。"
)


LOCAL_ONLY_REPLY = (
    "现在开着「只用本地模型」，可是本地模型这会儿用不了{why}。"
    "它要是正在下载或者刚拉起来，等一会儿就好；不想等，就在设置里把「只用本地模型」关掉，交给云端。"
)
_OR_LOCAL = "急用的话，也可以在设置里打开「只用本地模型」。"


def unavailable_reply(tried_providers: Sequence[str], troubles: Mapping[str, str] | None = None) -> str:
    """给用户看的降级说明；试过却都失败时记一条错误日志（原先由调用方记）。"""
    from core.local_brain_policy import local_only
    from core.multi_llm_router import is_local_provider

    if local_only():
        said = "、".join(f"{p} {t}".strip() for p, t in (troubles or {}).items())
        logger.error("开着「只用本地模型」,本地的都没答: %s", list(tried_providers))
        return LOCAL_ONLY_REPLY.format(why=f"（{said}）" if said else "")
    if not tried_providers:
        note_nothing_configured()
        return NOTHING_CONFIGURED_REPLY
    logger.error("所有提供商调用失败: %s", list(tried_providers))
    said = [f"{p} {(troubles or {}).get(p, '')}".strip() for p in dict.fromkeys(tried_providers)]
    from core.spare_model import way_out

    who = "所有 AI 服务" if any(map(is_local_provider, tried_providers)) else "云端"
    told = f"{who}这会儿都连不上（已尝试: {', '.join(said)}）。{_what_to_do(' '.join(said))}"
    return told + way_out(troubles or {}) + (_OR_LOCAL if who == "云端" else "")


def _what_to_do(said: str) -> str:
    if "额度" in said:
        return "可以充值，或者在面板「全部设置」里再加一家。"
    if "钥匙" in said:
        return "请在面板「全部设置」里检查 API Key。"
    return "多半是一时的；一直这样就在面板「全部设置」里检查 API Key 和网络。"


__all__ = ["NOTHING_CONFIGURED_REPLY", "note_nothing_configured", "unavailable_reply"]
