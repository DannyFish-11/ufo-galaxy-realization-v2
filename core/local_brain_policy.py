"""这一次启动要不要把本地模型拉起来、路由要不要先走本地 —— 判据只此一处。

只调云端 API 的笔记本上，以前每次开机照样会：选一个本地主脑 → 拉起 Ollama → 后台下载几个 GB → 用 CPU
把它常驻在内存里；路由又是「本地永远排最前」，于是每一句先问那个跑在 CPU 上的小模型。配了云端 API 的
机器用不到它，而这是整套系统在笔记本上最重的一块。

规则（自上而下，先命中先用）：

1. ``GALAXY_LOCAL_BRAIN=1`` / ``0`` —— 人明说的，照办；
2. 环境里写了 ``OLLAMA_MODEL``（不是进程自己从记录里推出来的）→ 要本地；
3. 显卡给了 MiniCPM-o 5.5（它只管实时对话，答不了文字）、又配了云端 API → 不拉起，别和它抢显存；
   人在面板「模型」页选过别的本地档位 / 型号 → 要本地；
4. 没配任何云端 API → 要本地（不然没有模型可用）；
5. 配了云端 API：有独立显卡（显存 ≥ 6 GB）→ 要本地；没有 → 不拉起，云端先走。

「不拉起」不是「不能用」：Ollama 本来就在跑、里面也有模型时，它仍在候选里，排在云端之后兜底。
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Callable, Mapping, Optional, Tuple

ENV = "GALAXY_LOCAL_BRAIN"

#: 任一有值 = 配了云端 API。启动横幅的「能不能对话」也用这一份（launcher/services.py）。
CLOUD_KEY_ENV_VARS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
    "XAI_API_KEY",
    "GROQ_API_KEY",
    "DASHSCOPE_API_KEY",
    "QWEN_API_KEY",
    "ZHIPU_API_KEY",
    "MOONSHOT_API_KEY",
    "MISTRAL_API_KEY",
    "TOGETHER_API_KEY",
    "PERPLEXITY_API_KEY",
    "ONEAPI_API_KEY",
    "GOOGLE_API_KEY",
    "MINIMAX_API_KEY",
)

_ON = ("1", "true", "yes", "on")
_OFF = ("0", "false", "no", "off")


def cloud_key_configured(env: Optional[Mapping[str, str]] = None) -> bool:
    from core.credential_vault import PLACEHOLDER_PREFIXES

    env = os.environ if env is None else env
    values = (str(env.get(k, "") or "").strip().lower() for k in CLOUD_KEY_ENV_VARS)
    return any(v and not v.startswith(PLACEHOLDER_PREFIXES) for v in values)


#: 显存低于这个数,本地模型要一半一半地在 CPU 上跑,不如云端(与 core/model_selection.py 的 B 档门槛同一个数)
MIN_VRAM_MB = 6000


@lru_cache(maxsize=1)
def _has_gpu() -> bool:
    try:
        from core.hardware_compute_profiler import get_compute_profile_sync

        return any(g.total_vram_mb >= MIN_VRAM_MB for g in get_compute_profile_sync().gpus or [])
    except Exception:  # noqa: BLE001 — 问不出来按没有算：云端已经配好，少起一个本地模型不影响对话
        return False


def local_brain_wanted(
    *, has_cloud: Optional[bool] = None, has_gpu: Optional[Callable[[], bool]] = None
) -> Tuple[bool, str]:
    """返回 ``(要不要, 为什么)``。``has_cloud`` 由路由传它真实登记到的云端厂商；不传就看环境里的 key。"""
    raw = os.environ.get(ENV, "").strip().lower()
    if raw in _ON:
        return True, f"{ENV}=1"
    if raw in _OFF:
        return False, f"{ENV}=0"
    from core.derived_env import is_exported

    if os.environ.get("OLLAMA_MODEL", "").strip() and not is_exported("OLLAMA_MODEL"):
        return True, "环境里指定了 OLLAMA_MODEL"
    from core.model_catalog import active_tags, chosen_on_purpose
    from core.omni_engine import TAG

    has_cloud = cloud_key_configured() if has_cloud is None else has_cloud
    if has_cloud and TAG in active_tags():
        return False, "显卡留给实时对话的 MiniCPM-o 5.5，文字和干活走云端"
    if chosen_on_purpose():
        return True, "在面板里选过本地模型"
    if not has_cloud:
        return True, "没有配云端 API"
    if (has_gpu or _has_gpu)():
        return True, "有独立显卡"
    return False, "配了云端 API、这台没有够用的独立显卡"


__all__ = ["CLOUD_KEY_ENV_VARS", "ENV", "cloud_key_configured", "local_brain_wanted"]
