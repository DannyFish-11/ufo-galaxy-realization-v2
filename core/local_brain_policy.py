"""本地模型的两件事，判据只此一处：谁来答（:func:`who_answers`），开机要不要把它拉起来（:func:`local_brain_wanted`）。

**谁来答（所有者定的分工）**：本地管交互，云端做事。

* 说话、快答、自己看一眼要不要开口 —— 本地先答，不在就云端；说话时本地几秒出不了第一个字也换云端
  （只有字，不带画面；``core/routing_tail.keeps_up``）；
* 做事（智能体、团队、操作电脑、写东西）—— 配了云端就只走云端。云端临时全断时**不**悄悄换成本地小模型：
  照实说，做到一半的留着、通了接着做（``core/side_talk.py``）；
* 没配云端 —— 都由本地来；
* 设置里的总闸「只用本地模型」（``GALAXY_LOCAL_ONLY``）打开 —— 都由本地模型来，不问云端的模型。自动分工失灵、
  云端断了、或者就是不想出网时，人手一扳就行。双本地模型的档位同样归它管：说话一台、做事一台。

**要不要拉起来**：只调云端 API 的笔记本上，以前每次开机照样会选一个本地主脑 → 拉起 Ollama → 后台下载几个 GB
→ 用 CPU 把它常驻在内存里，而这是整套系统在笔记本上最重的一块。规则自上而下，先命中先用：

1. 总闸「只用本地模型」开着 → 要；
2. ``GALAXY_LOCAL_BRAIN=1`` / ``0`` —— 人明说的，照办；
3. 环境里写了 ``OLLAMA_MODEL``（不是进程自己从记录里推出来的）→ 要；
4. 显卡给了 MiniCPM-o 5.5（它只管实时对话，答不了文字）、又配了云端 API → 不拉起，别和它抢显存；
   人在面板「模型」页选过别的本地档位 / 型号 → 要；
5. 没配任何云端 API → 要（不然没有模型可用）；
6. 配了云端 API：有独立显卡（显存 ≥ 6 GB）→ 要；没有 → 不拉起，说话也走云端。

「不拉起」不是「不能用」：Ollama 本来就在跑、里面也有模型时，交互照样可以用它。
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Any, Callable, Iterable, List, Mapping, Optional, Tuple

ENV = "GALAXY_LOCAL_BRAIN"
#: 总闸「只用本地模型」
ENV_ONLY = "GALAXY_LOCAL_ONLY"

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


def local_only() -> bool:
    """总闸「只用本地模型」开着吗。"""
    return os.environ.get(ENV_ONLY, "").strip().lower() in _ON


def _stays_home(name: str, cfg: Any) -> bool:
    """问它的话不出家门：本地模型，或者人自己在本机 / 局域网里起的服务。"""
    from core.multi_llm_router import is_local_provider
    from core.voice_duplex_session import is_local_endpoint

    return is_local_provider(name, cfg) or is_local_endpoint(str(getattr(cfg, "base_url", "") or ""))


def who_answers(providers: Mapping[str, Any], names: Iterable[str], *, talk: bool) -> List[str]:
    """*names* 里这一次轮得到谁（次序不变）。``providers``：路由登记着的那些厂商；``talk``：是交互，不是做事。"""
    from core.multi_llm_router import is_local_provider

    names = list(names)
    if local_only():
        return [n for n in names if n in providers and _stays_home(n, providers[n])]
    if talk or not has_cloud(providers):
        return names
    return [n for n in names if n not in providers or not is_local_provider(n, providers[n])]


def has_cloud(providers: Mapping[str, Any]) -> bool:
    """配了云端没有（此刻通不通不管；临时找来的备用不算）。"""
    from core.multi_llm_router import is_local_provider

    return any(not is_local_provider(n, c) and not getattr(c, "spare", False) for n, c in providers.items())


def cloud_thinks(router: Any) -> Tuple[bool, str]:
    """动手前推演、对着原文核、几个人商讨这几样做不做得了:它们归做事的云端模型,本地模型只管交互、不参与。"""
    if local_only():
        return False, "打开了「只用本地模型」"
    backend = getattr(router, "get_execution_backend", None)  # 主线传进来的是门面,厂商表在它后面的执行层
    providers = getattr(backend() if backend else router, "providers", None)
    if providers is not None and not has_cloud(providers):
        return False, "没配云端模型"
    return True, "做事的云端模型"


def local_brain_wanted(
    *, has_cloud: Optional[bool] = None, has_gpu: Optional[Callable[[], bool]] = None
) -> Tuple[bool, str]:
    """返回 ``(要不要, 为什么)``。``has_cloud`` 由路由传它真实登记到的云端厂商；不传就看环境里的 key。"""
    if local_only():
        return True, "打开了「只用本地模型」"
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


__all__ = [
    "CLOUD_KEY_ENV_VARS",
    "ENV",
    "ENV_ONLY",
    "cloud_key_configured",
    "cloud_thinks",
    "has_cloud",
    "local_brain_wanted",
    "local_only",
    "who_answers",
]
