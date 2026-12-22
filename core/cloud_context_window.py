"""core/cloud_context_window.py —— 这一轮只可能由云端模型来答时,窗口有多大。

主循环的压缩阈值与油表原先一律问「本机主脑开多长」。只配了云端密钥、本机没有模型的人(最常见的用法),
本机主脑是空的,那边退回默认上限 4096:系统提示词加工具一装就过七成,于是每条工具结果后面都跟着一句
「下一轮就会溢出,现在必须整理」,历史每轮都被压一次 —— 而答话的模型其实能吃十几万 token。

各家窗口不同,用户自己加的端点更说不准,这里不逐个登记(过期了没人知道),取一个主流云端型号都够得着的数。
本机也有模型可用时返回 0:这一轮可能落到本机,仍按本机那个小的算。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: 只走云端时按多大算(token)
CLOUD_WINDOW = 64_000


def cloud_only_window() -> int:
    """只有云端厂商可用时返回 :data:`CLOUD_WINDOW`;有本机模型、或一个都没配时返回 0(由调用方按本机算)。"""
    try:
        from core.multi_llm_router import get_llm_router, is_local_provider

        providers = get_llm_router().providers
        if providers and not any(is_local_provider(name, cfg) for name, cfg in providers.items()):
            return CLOUD_WINDOW
    except Exception as exc:  # noqa: BLE001 — 判不了就按本机那条老路
        logger.debug("云端窗口判不了,按本机算: %s", exc)
    return 0


__all__ = ["CLOUD_WINDOW", "cloud_only_window"]
