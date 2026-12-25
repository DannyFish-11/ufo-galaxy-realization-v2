"""
多 LLM 智能路由器 (Multi-LLM Router)
=====================================

真正的多提供商路由，直接调用 OpenAI / Claude / Gemini / DeepSeek / Ollama，
根据任务类型智能选择最优模型，支持故障转移和负载均衡。
"""

import asyncio
import json
import logging
import math
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from core.credential_vault import PLACEHOLDER_PREFIXES
from core.llm_unavailable_reply import note_nothing_configured
from core.model_catalog import SLOT_REASONING
from core.model_openness import treat_as_open_source as _treat_as_open_source
from core.routing_tail import last_resort, seeing_first, unlisted_available

logger = logging.getLogger("Galaxy.LLMRouter")


# ───────────────────── 数据模型 ─────────────────────


from core.llm_types import (  # noqa: E402,F401  —— 重新导出,给既有 import 用
    LLMResponse,
    ProviderConfig,
    ProviderStatus,
    RoutingDecision,
    RoutingPurpose,
    TaskType,
)

# 契约(TaskType / ProviderStatus / ProviderConfig / RoutingDecision / LLMResponse)
# 搬去了 core/llm_types.py,适配器搬去了 core/llm_adapters.py。这里**原样再导出**:
# 全仓有十几处按 `from core.multi_llm_router import ProviderConfig` 这样写,
# 拆分不该让它们跟着改 —— 改了就是把一次内部整理变成一次全仓改动。
from core.local_llm_policy import LOCAL_SOURCE_TYPES  # noqa: E402,F401

# ───────────────────── 路由策略 ─────────────────────

# PR-3: Local LLM provider role clarification.
# Ollama is a first-class local provider registered in the unified policy
# layer via MultiLLMRouter._discover_providers().  It participates in the
# provider selection logic when OLLAMA_URL is configured.  Its role in the
# routing preferences is as a low-priority fallback for GENERAL tasks,
# reflecting that local models typically have lower capability ceilings than
# remote API providers but do not require network access or API keys.
# Local VLM / multimodal providers (e.g. LLaVA served via Ollama) are
# NOT governed by this router; they are extension-layer capabilities handled
# via core/multimodal/* and are not part of the main-chain model supply.
LOCAL_LLM_PROVIDER_ROLE: str = (
    "MULTI_LLM_ROUTER::LOCAL_LLM_PROVIDER_ROLE_PR3: "
    "ollama is a registered local LLM provider in the unified routing policy "
    "layer.  It is eligible for GENERAL task fallback when OLLAMA_URL is set. "
    "Local VLM / multimodal providers are extension-layer capabilities, "
    "NOT governed by this router.  Closes PR-3 local-provider role clarity."
)

# _get_key() 短 provider 名 → 真实 .env / os.environ 长名的映射。
#
# 关键背景:_get_key() 在 _discover_providers() 里全部按短名调用(如
# self._get_key("deepseek")),但 .env / os.environ / UnifiedConfig._load_env()
# 存的都是长名(如 DEEPSEEK_API_KEY，小写存成 deepseek_api_key)——短名
# "deepseek" 从未真正命中过 unified_config 或 os.environ 里的任何一层，
# _get_key() 事实上只有 CredentialVault(层 2)显式按短名写入时才会命中，
# ENV/.env(层 1 的 flat 兜底 + 层 3)从未真正生效过。真机复现过:「模型」tab
# 存的任何 API Key(DeepSeek/OpenAI/Anthropic/……全部受影响，不止某一家)
# 保存当次生效(setConfig 同步写了 os.environ)，但重启新进程后一律读不回来。
_PROVIDER_ENV_KEY_MAP: Dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "openai_base": "OPENAI_API_BASE",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
    "xai": "XAI_API_KEY",
    "meta": "META_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "agnes": "AGNES_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "qwen": "QWEN_API_KEY",
    "zhipu": "ZHIPU_API_KEY",
    # 通用端点的 base_url 覆盖。海外访问走 Z.ai 的同构端点
    # https://api.z.ai/api/paas/v4 —— 型号/协议/鉴权与国内一致,只有域名不同,
    # 所以沿用 openai_base 那条先例(短键覆盖 base_url),不另开 provider 条目。
    "zhipu_base": "ZHIPU_API_BASE",
    # 故意不是 ZHIPU_API_KEY:见 PROVIDER_REGISTRY 里 zhipu_coding 条目的注释 ——
    # 用独立的 env 名,才能保证"配了 zhipu 聊天 key"和"选择接编码套餐"是两件事,
    # 不会互相牵连。
    "zhipu_coding": "ZHIPU_CODING_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "step": "STEP_API_KEY",
    "mimo": "MIMO_API_KEY",
    "moonshot": "MOONSHOT_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
    "groq": "GROQ_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "ollama": "OLLAMA_URL",
    "oneapi": "ONEAPI_API_KEY",
    "oneapi_url": "ONEAPI_URL",
}

# 任务类型 → 提供商优先级
# LOCAL-BRAIN-FIRST: Ollama 被移到第一位作为本地主脑优先策略。
# 只有本地模型不可用或能力不足时才回退到云端 API。
# 云端结果会回流到本地主脑进行整合。
TASK_ROUTING_PREFERENCES: Dict[TaskType, List[str]] = {
    # 本地主脑优先，API 专科后备
    # 2026-07-15: 移除 "hf_local"——其内部适配器从未被实现过,故永远不会注册,
    #   却曾占据每个列表的第 2 位,污染自动选择顺序。发现/注册代码保留在别处,
    #   仅从偏好列表里剔除。每个列表仍以本地 ollama 主脑打头。
    # 2026-07-15: 把已注册但从未进偏好列表的 agnes/moonshot/openrouter 接入自动路由——
    #   agnes(免费+多模态+工具)排在便宜开源之后、专有之前;moonshot(Kimi)入
    #   CODING/GENERAL/FAST_RESPONSE 尾;openrouter(聚合器)入 GENERAL/ANALYSIS 尾。
    # 2026-05-29: 新增 minimax/step/mimo 三个国产提供商
    # 2026-07-10: 新增 meta(Muse Spark 1.1,agentic/多模态/1M ctx)——
    # 定位在专有兜底梯队,agentic 任务(AGENT_CONTROL/CODING/PLANNING)优先级靠前
    # xai 补入:策略层 YAML 的 reasoning 一直有它,执行层这张表却没有 —— 两份真相里
    # 只存在于一侧的 provider,在另一条路上等于不存在。已加守卫测试防止再漂。
    TaskType.REASONING: ["ollama", "anthropic", "openai", "meta", "deepseek", "google", "qwen", "step", "xai"],
    TaskType.FAST_RESPONSE: ["ollama", "deepseek", "mimo", "agnes", "groq", "google", "openai", "zhipu", "moonshot"],
    TaskType.CODING: ["ollama", "deepseek", "qwen", "anthropic", "openai", "meta", "step", "mimo", "moonshot"],
    TaskType.CREATIVE: ["ollama", "openai", "anthropic", "mistral", "deepseek", "minimax"],
    TaskType.ANALYSIS: [
        "ollama",
        "anthropic",
        "openai",
        "meta",
        "deepseek",
        "google",
        "perplexity",
        "qwen",
        "step",
        "openrouter",
    ],
    TaskType.PLANNING: [
        "ollama",
        "anthropic",
        "openai",
        "meta",
        "deepseek",
        "xai",
        "qwen",
        "minimax",
        "step",
    ],
    TaskType.AGENT_CONTROL: ["ollama", "anthropic", "openai", "meta", "deepseek", "minimax", "step"],
    TaskType.GENERAL: [
        "ollama",
        "openai",
        "anthropic",
        "meta",
        "deepseek",
        "agnes",
        "google",
        "qwen",
        "zhipu",
        "minimax",
        "step",
        "mimo",
        "moonshot",
        "openrouter",
    ],
}

# ───────────────────────────────────────────────────────────────────────────
# 开源优先策略（OPEN-SOURCE-FIRST）
# ───────────────────────────────────────────────────────────────────────────
# 用户设计：以开源模型为主。本地原生多模态主脑(ollama/hf_local)是基座；
# 云端调用也优先开源模型 API（DeepSeek/Qwen/GLM/Llama-via-groq 等），
# 专有模型(OpenAI/Anthropic/Google/xAI)作为可选高端兜底，排在最后。
#
# 当 GALAXY_OPENSOURCE_FIRST != "false"（默认开启）时，route() 会把开源
# 提供商整体提到专有提供商之前，同时严格保持各自原有的任务偏好相对顺序。
OPEN_SOURCE_PROVIDERS: set = {
    "ollama",  # 本地原生多模态主脑（Gemma4 / MiniCPM-o）
    "hf_local",  # 本地 HuggingFace 模型
    "local_openai",  # 本地 OpenAI 兼容服务(llama.cpp SYCL/Vulkan、OpenVINO Model Server)
    "agnes",  # Agnes AI（全模态免费 API，开放/免费档友好）
    "deepseek",  # DeepSeek（开源权重）
    "qwen",  # 通义千问（开源权重）
    "zhipu",  # 智谱 GLM（开源权重）
    "groq",  # Groq 托管 Llama 等开源模型
    "minimax",  # MiniMax（部分开源）
    "step",  # 阶跃 StepFun
    "mimo",  # 小米 MiMo（开源）
    "moonshot",  # Kimi / Moonshot（Kimi-K2 开源）
    "mistral",  # Mistral（开源权重）
    "oneapi",  # OneAPI 聚合层（通常聚合开源模型）
}

# 专有闭源提供商（仅作高端兜底，开源优先时排最后）
PROPRIETARY_PROVIDERS: set = {
    "openai",
    "anthropic",
    "google",
    "xai",
    "perplexity",
}


def reorder_open_source_first(provider_order: List[str]) -> List[str]:
    """把开源提供商整体前移到专有提供商之前，保持各自原相对顺序（稳定排序）。

    纯函数、无副作用，便于单测。未知提供商按"开源"处理（更符合本仓库以开源
    自托管/聚合为主的现状），不会被错误地降级到专有兜底之后。

    刻意保持 **provider 粗粒度**，不改成按模型判
    ------------------------------------------------
    "按模型区分开闭源"这件事落在 ``_score()``（见 core/model_openness.py），不落在这里，
    原因是本函数是**预排序**：调用它时具体型号还没选出来（型号由后面的
    ``select_model_by_complexity()`` 按复杂度决定），此处没有可判的模型。真正的细判在
    ``_score()`` 里做，那时型号已知。

    因此别把这里"顺手改成"按模型判——那需要把型号解析器传进来，而它与本函数在
    ``route()`` 里的调用位置（候选还是一串纯 provider 名）不匹配。两处对**未登记**
    provider 的结论一致（都按开源），所以粗粒度预排序 + 细粒度打分不会互相打架。
    """
    open_src = [p for p in provider_order if p not in PROPRIETARY_PROVIDERS]
    proprietary = [p for p in provider_order if p in PROPRIETARY_PROVIDERS]
    return open_src + proprietary


# ───────────────────────────────────────────────────────────────────────────
# 角色 → 脑 绑定（大小模型配合的执行层映射）
# ───────────────────────────────────────────────────────────────────────────
# Octo 式多 Agent 协作里，每个角色绑定"最便宜够用"的脑：
#   - 执行/感知类角色 → 本地小模型优先（便宜、私密、够用）
#   - 审核/推理/协调类角色 → 开源大模型 API 优先（更强、攻坚/把关）
# 返回值由 select_brain_for_role() 解析为具体 (provider, model)。
ROLE_BRAIN_HINTS: Dict[str, Dict[str, Any]] = {
    # 把关角色：审核 / 推理 / 协调 → **常驻云端**，而不是"本地不够用才降级"。
    #
    # ``prefer_remote`` 为什么必须显式写出来
    # --------------------------------------
    # 这一类的价值在于**换一个脑子看**，不只是"找个强的看"。原来它只写了
    # ``prefer_local: False``，实现上等于"走质量优先"，而质量优先在平局时会因为
    # 本地零成本 + 开源加分而选本地 —— 本地能力档还写死成 1 时这个洞看不出来，
    # 一旦按实际装的东西算(35B → 3 档)，critic/reviewer 立刻全落回本地，
    # 于是**同一个脑子既做又审**，「本地做、云端审」当场作废。实测见
    # tests/test_role_routing_prefers_capability.py 的 C 组。
    #
    # 它是偏好不是硬性要求：一个云端 provider 都没配时照样回落本地(纯本地方案
    # 必须能跑)。只是有云端时不让本地把审核也抢走。
    "critic": {"prefer_local": False, "prefer_remote": True, "task_type": TaskType.REASONING, "min_complexity": 0.7},
    "reviewer": {"prefer_local": False, "prefer_remote": True, "task_type": TaskType.REASONING, "min_complexity": 0.7},
    "reasoner": {"prefer_local": False, "prefer_remote": True, "task_type": TaskType.REASONING, "min_complexity": 0.7},
    "coordinator": {
        "prefer_local": False,
        "prefer_remote": True,
        "task_type": TaskType.PLANNING,
        "min_complexity": 0.6,
    },
    "planner": {"prefer_local": False, "prefer_remote": True, "task_type": TaskType.PLANNING, "min_complexity": 0.6},
    "analyst": {"prefer_local": False, "prefer_remote": True, "task_type": TaskType.ANALYSIS, "min_complexity": 0.6},
    # 派活角色：动作分发/取数 → 本地【硬】优先(设计意图:本地做、云端审,
    # 不让云端强模型抢走 executor)。这一类干的是"把事做掉"，不是"做得多好"。
    "executor": {"prefer_local": True, "task_type": TaskType.FAST_RESPONSE, "min_complexity": 0.0},
    "worker": {"prefer_local": True, "task_type": TaskType.GENERAL, "min_complexity": 0.0},
    "researcher": {"prefer_local": True, "task_type": TaskType.GENERAL, "min_complexity": 0.0},
    # 产出角色：写代码 / 写东西 → **按能力选，不按位置选**。
    #
    # 这两个原来在上面那一类里(prefer_local=True，硬优先本地)。那是错的分类：
    # 产出质量直接是交付物本身，"就近"不是它该优化的东西。本地放着 35B 就该本地
    # 出，放着 e2b 就该云端出 —— 判据是**谁更强**，不是谁更近。
    #
    # 光改这一行还不够：本地的能力档此前写死成 1(见 PROVIDER_QUALITY_TIER 上方的
    # 说明)，于是走质量优先必然输给任何云端，"优先强模型"在本地放着 35B 时也只会
    # 派到云端去。两处一起改，这条分类才真的成立。
    "coder": {"prefer_local": False, "task_type": TaskType.CODING, "min_complexity": 0.5},
    "writer": {"prefer_local": False, "task_type": TaskType.CREATIVE, "min_complexity": 0.4},
}

# ───────────────────────────────────────────────────────────────────────────
# 做任务的"按实际情况选模型"——能力质量分层（粗粒度，可经 env 覆盖）
# ───────────────────────────────────────────────────────────────────────────
# 用户规则：做任务时【能力最强优先】，适度看 token，按需看延迟。
# 这里给每个提供商一个粗略"能力档"（3=前沿/最强, 2=强, 1=本地轻量）。
# 注意：这是质量导向，区别于 TASK_ROUTING_PREFERENCES（那是交流基座的本地/开源优先）。
# DeepSeek/Qwen/GLM 等强开源模型同列 tier 3，确保"以开源为主"也能拿到最强档。
PROVIDER_QUALITY_TIER: Dict[str, int] = {
    # tier 3 —— 前沿能力（含强开源大模型）
    "anthropic": 3,
    "openai": 3,
    "google": 3,
    "xai": 3,
    "deepseek": 3,
    "qwen": 3,
    "zhipu": 3,
    # tier 2 —— 强
    "minimax": 2,
    "step": 2,
    "moonshot": 2,
    "mistral": 2,
    "groq": 2,
    "mimo": 2,
    "perplexity": 2,
    "oneapi": 2,
    "agnes": 2,
    "openrouter": 2,
}

#: 本地 provider 的能力档**不写死** —— 见 :func:`_provider_quality_tier`。
#:
#: 这里原来有三行 ``"ollama": 1, "hf_local": 1, "local_openai": 1``，注释是
#: "本地轻量(无 GPU 笔电主脑)"。那是装 Gemma-e2b 时代的假设：C 档推理位是
#: 35B-A3B、D 档是 9B 稠密，一律判 1 档的后果是**一旦走质量优先路径，本地必输
#: 给任何云端**，无论机器上实际装的是什么。
#:
#: 现在按**推理位上真正选中的那个型号**算(core.model_catalog.local_reasoning_quality_tier)。

#: 名字带这些词根的 provider 按本地处置(用于**没有** ProviderConfig 可查的调用点)。
#:
#: 正路是看 ``ProviderConfig.source_type``(见 ``core.local_llm_policy.LOCAL_SOURCE_TYPES``) ——
#: 那是配出来的、不写死名单。这份词根表只是 :func:`_provider_quality_tier`
#: 这种"只拿到一个名字"的场合的兜底，命中不了也只是退回表里的静态档，不会出错。
_LOCAL_NAME_HINTS: Tuple[str, ...] = ("ollama", "hf_local", "local_openai")


def is_local_provider(name: str, cfg: Optional["ProviderConfig"] = None) -> bool:
    """这个 provider 算不算"本地"。

    有 ``cfg`` 就看 ``source_type``(唯一权威，且是配出来的)；只有名字时退回词根匹配。
    """
    if cfg is not None:
        return cfg.source_type in LOCAL_SOURCE_TYPES
    return name in _LOCAL_NAME_HINTS


def _provider_quality_tier(name: str, cfg: Optional["ProviderConfig"] = None) -> int:
    """读提供商能力档；支持 env 覆盖 GALAXY_QUALITY_TIER_<PROVIDER>=N。

    **本地这一侧按实际装的东西算**，不再是写死的 1。取值来自
    :func:`core.model_catalog.local_reasoning_quality_tier` —— 它看的是当前档位
    **推理位上真正选中的那个型号**：35B-A3B 判 3、9B/12B 判 2、e2b/e4b 判 1。

    于是"写代码/写东西优先用强模型"这句话在本地放着 35B 时才真的成立 ——
    此前无论装什么，本地在质量优先路径上都固定输给云端。

    env 覆盖仍然最优先：显式写了 ``GALAXY_QUALITY_TIER_OLLAMA=3`` 就照它办，
    人比推断更权威。
    """
    import os as _os

    ov = _os.environ.get(f"GALAXY_QUALITY_TIER_{name.upper()}")
    if ov:
        try:
            return int(ov)
        except ValueError:
            pass
    if is_local_provider(name, cfg):
        try:
            from core.model_catalog import local_reasoning_quality_tier  # noqa: PLC0415

            return local_reasoning_quality_tier()
        except Exception as exc:  # noqa: BLE001 —— 取不到档位不能让路由崩
            logger.debug("本地能力档解析失败，按静态表处理: %s", exc)
    return PROVIDER_QUALITY_TIER.get(name, 2)


# 提供商 → 推荐模型 (2026-05-29 全面更新)
#: **目录里有、但这张表故意不用的型号** —— 每一个都要写清为什么。
#:
#: 存在的理由:``PROVIDER_MODEL_MAP`` 是选型号的唯一入口
#: (``select_model_by_complexity`` 只读它,读不到才落 ``default_model``),
#: registry 的 ``models`` 列表**从不参与选型**。所以一个型号进了目录却没进这张表,
#: 运行时与"没加"是同一件事。
#:
#: 这一点本身没问题 —— 各家的旧档留在目录里当回退是有用的(用户可以显式指名,
#: ``/models`` 对账也要认它们)。有问题的是**分不清哪些是有意留的、哪些是忘了接的**:
#: 上一轮加的 gpt-6-astra / gemini-3.8-flash / glm-5.3-flash 就是这样静静躺了几天,
#: 而它们本该是各自那一档最该被选中的型号。
#:
#: 所以把"有意留着"写成一份**要给理由**的名单,剩下的由
#: ``tests/test_every_catalogued_model_has_a_home.py`` 挡:目录里出现一个既不在
#: 选择表、又不在这份名单里的型号,门当场红。忘了接的新型号自己会喊。
FALLBACK_ONLY_MODELS: Dict[str, Dict[str, str]] = {
    "openai": {
        "gpt-5.6-sol": "就是 gpt-5.6 的另一个名字(旗舰 Sol 的全称),表里用短名即可,两个都排等于同一个型号占两格",
        "gpt-5.3-codex": "编码专用档。没有一手依据说它在本仓的 CODING 场景强过 gpt-5.6,不凭感觉排",
        "gpt-5.5": "上一代旗舰,5.6 家族顶替之后留作这一家自己的旧档回退",
        "gpt-4o": "更老的一代,留作旧档回退(也是不少第三方中转唯一认的串)",
    },
    "anthropic": {
        "claude-fable-5-1": "这一档的定位与 opus/sonnet 的分工没有一手依据,不凭感觉给它安排任务槽",
        "claude-opus-5": "上一代 opus($5/$25),2026-09-22 被 opus-5-5($4/$20)顶替,留作旧档回退",
        "claude-sonnet-5": "上一代 sonnet,2026-09-28 被同价的 sonnet-5-5 顶替,留作旧档回退",
    },
    "google": {
        "gemini-3.7-flash": "上一代 flash,3.8 顶替之后留作旧档回退",
        "gemini-3.6-flash": "更早一代 flash,留作旧档回退",
        "gemini-3.5-flash": "2026-09-06 之前八格全用它;抬到 3.8 之后留作旧档回退",
        "gemini-3.5-flash-lite": "更省的一档,本仓的 FAST_RESPONSE 已由 3.8-flash 承担",
        "gemini-3.5-pro": "Pro 与新一代 flash 谁更适合重档没有一手实测,不排;要用请显式指名",
        "gemini-2.5-pro": "上一个大版本的 Pro,留着是因为不少中转只认这个串",
    },
    "xai": {
        "grok-4.5": "上一代旗舰。4.6 与它同基座、靠后训练提升,4.5 留作这一家自己的旧档回退",
        "grok-4.3": "更早一代,留着是因为部分中转只认这个串;正常选路不该落到它",
    },
    "agnes": {"agnes-2.0-flash": "上一代免费档。2.5-flash 已承担全部任务槽,它留作 2.5 临时不可用时的兜底"},
    "mistral": {
        "mistral-medium-3": "中档。large-3 已覆盖全部任务槽,没有依据说中档在哪一格更合适",
        "mistral-large-2": "上一代旗舰,留作 large-3 之外的旧档回退",
    },
    "qwen": {
        "qwen3.7-max": "上一代旗舰,3.8-max 顶替之后留作旧档回退",
        "qwen3.7-coder": "上一代编码档,3.8-coder 顶替之后留作旧档回退",
        "qwen3-235b-a22b": "开源权重档,与 max 线不是同一条,留作显式指名用",
    },
    "zhipu": {
        "glm-5.2": "上一代重档,2026-08-27 被 5.3 顶替,留作旧档回退",
        "glm-5.1": "更早一代重档,留作旧档回退",
        "glm-5.1-flash": "上一代快档,现由 5.3-flash 承担",
        "glm-4-plus": "GLM-4 世代的加强档,留着是因为部分中转只认这个串",
    },
    "minimax": {"MiniMax-M2.5": "上一代。M3/M2.7 已覆盖重快两档,它留作旧档回退"},
    "step": {"step-3.7-mini": "最小档,turbo 已承担 FAST_RESPONSE"},
    "mimo": {"mimo-v2.5-standard": "中档,pro/lite 已覆盖两端"},
    "moonshot": {
        "kimi-k2.5": "上一代。k3/k2.6 已覆盖现用的四格,它留作旧档回退",
        "moonshot-v1-128k": "Kimi 改名之前的串,留着是因为部分中转仍按它路由",
    },
    "perplexity": {
        "sonar-reasoning-pro": "检索+推理档;本仓把 REASONING 给了 deep-research,两者定位重叠,不重复排",
        "sonar": "基础档,sonar-pro 已承担 GENERAL/ANALYSIS",
    },
}


PROVIDER_MODEL_MAP: Dict[str, Dict[TaskType, str]] = {
    "openai": {
        # GPT-5.6 家族(2026-07-09 GA,2026-08-15 联网复核型号 id 仍正确):
        # gpt-5.6 = 旗舰 Sol 的别名(1.05M ctx/128K out);terra=日常均衡;
        # luna=快而省。价位在 2026-07-30 降过一轮(terra -20%、luna -80%,
        # sol 未变)——型号 id 不受影响,这里不复述具体数字,理由同 deepseek
        # 那条注释:没有一手定价页确认前不改会影响路由的 cost_in/cost_out。
        # 2026-09-06:REASONING 升到 gpt-6-astra。此前它只进了 registry 目录、
        # 没进这张表 —— 而**选型号只读这张表**(select_model_by_complexity),
        # 目录里的 models 列表从不参与选型。于是"加了一个最强的型号"和"没加"
        # 在运行时是同一件事,连为它写的 ResponsesAdapter 都一次都不会被触发。
        #
        # 只给 REASONING,不给 AGENT_CONTROL / CODING:它的工具调用**必须走
        # Responses**(MODEL_QUIRKS),而那条传输没有逐字流式。推理那一格本来就
        # 少有逐字体感需求,工具重的那几格换过去会让每一轮都变成"一次性出现"。
        TaskType.REASONING: "gpt-6-astra",
        TaskType.FAST_RESPONSE: "gpt-5.6-luna",
        TaskType.CODING: "gpt-5.6",
        TaskType.CREATIVE: "gpt-5.6",
        TaskType.ANALYSIS: "gpt-5.6",
        TaskType.PLANNING: "gpt-5.6",
        TaskType.AGENT_CONTROL: "gpt-5.6",
        TaskType.GENERAL: "gpt-5.6-terra",
    },
    "anthropic": {
        # 2026-09-29:opus-5 → opus-5-5、sonnet-5 → sonnet-5-5。**选型号只读这张表**,
        # 只改登记表的 models 目录,运行时等于没加。
        TaskType.REASONING: "claude-opus-5-5",
        # FAST_RESPONSE 用 haiku:它本来就是这一档的型号,而在此之前它只躺在
        # 目录里、一格也没占,等于登记了却永远选不到。
        TaskType.FAST_RESPONSE: "claude-haiku-4-5-20251001",
        TaskType.CODING: "claude-sonnet-5-5",
        TaskType.CREATIVE: "claude-opus-5-5",
        TaskType.ANALYSIS: "claude-opus-5-5",
        TaskType.PLANNING: "claude-opus-5-5",
        TaskType.AGENT_CONTROL: "claude-sonnet-5-5",
        TaskType.GENERAL: "claude-sonnet-5-5",
    },
    "google": {
        # 2026-09-06:全部从 gemini-3.5-flash 抬到 gemini-3.8-flash。
        #
        # 这一格修的是**两处权威说了两句不同的话**:registry 里 google 的
        # default_model 早已是 gemini-3.8-flash,而这张表八格全钉在 3.5-flash,
        # 于是路由器永远选 3.5 —— 目录里那个"默认"从来没生效过。
        #
        # 旁边原本还留着一句"Pro 上线后把 CODING/PLANNING/AGENT 升回去"。
        # gemini-3.5-pro 早就在目录里了,那句话的条件满足过、没人回来改 ——
        # 一条**过期的待办**留在注释里,比没有更糟。现在不留待办:3.5-pro
        # 与 3.8-flash 谁更适合这几格,没有一手依据,就不凭感觉排;它留在
        # FALLBACK_ONLY_MODELS 里,想用的人显式指名即可。
        TaskType.REASONING: "gemini-3.8-flash",
        TaskType.FAST_RESPONSE: "gemini-3.8-flash",
        TaskType.CODING: "gemini-3.8-flash",
        TaskType.CREATIVE: "gemini-3.8-flash",
        TaskType.ANALYSIS: "gemini-3.8-flash",
        TaskType.PLANNING: "gemini-3.8-flash",
        TaskType.AGENT_CONTROL: "gemini-3.8-flash",
        TaskType.GENERAL: "gemini-3.8-flash",
    },
    "meta": {
        # 2026-09-06:全部改回 muse-spark(现为 1.3)。**这一格改错过一次,而且是
        # 被上游的一句错注释带错的**,过程记在这儿:
        #
        #   · 某一版把这里从 "muse-spark-1.1" 改成 Llama-4,理由写的是
        #     「registry 注释已明确它并非真实模型」。
        #   · 那句 registry 注释本身是错的 —— Muse Spark 一直是 Meta 真实的
        #     **闭源 agentic 线**,只是和开源 Llama 不是一条线。
        #   · 于是这一格从"指着一个被误判为假的真型号",变成"指着另一条产品线的
        #     型号",而那条线的自家 API 后来还关停了。
        #
        # 一次错判被下游照抄,是这类错误最典型的传播方式。所以两边的注释都写长了:
        # registry 那条讲清 Meta 有两条线,这条讲清它被带错过。
        #
        # 这一家只登记了一个型号,所以八个槽位同值。**仍然逐个写出来**而不是删掉
        # 这一格:map 对每个 TaskType 都有值时消费方永远取 map 值、不落到
        # default_model;删了这格反而是换一套语义,不是简化。
        TaskType.REASONING: "muse-spark-1.3",
        TaskType.FAST_RESPONSE: "muse-spark-1.3",
        TaskType.CODING: "muse-spark-1.3",
        TaskType.CREATIVE: "muse-spark-1.3",
        TaskType.ANALYSIS: "muse-spark-1.3",
        TaskType.PLANNING: "muse-spark-1.3",
        TaskType.AGENT_CONTROL: "muse-spark-1.3",
        TaskType.GENERAL: "muse-spark-1.3",
    },
    "xai": {
        # Grok 4.6(联网核实 2026-08-12 发布,多源交叉确认):同 4.5 的 V9 基座/1.5T
        # 参数,靠后训练(SFT+RL)提升而非放大规模;500K 上下文,$2/M 输入 $6/M 输出。
        # Artificial Analysis Intelligence Index 与 GPT-5.6 Sol 打平,是当前智能
        # 前沿里最便宜的一档 —— 升为默认档,4.5 仍是有效型号,保留在 registry 里
        # 作为该家自己的旧档回退(不是"已下线,不该出现"那种要清掉的幽灵)。
        TaskType.REASONING: "grok-4.6",
        TaskType.FAST_RESPONSE: "grok-4.6",
        TaskType.CODING: "grok-4.6",
        TaskType.CREATIVE: "grok-4.6",
        TaskType.ANALYSIS: "grok-4.6",
        TaskType.PLANNING: "grok-4.6",
        TaskType.AGENT_CONTROL: "grok-4.6",
        TaskType.GENERAL: "grok-4.6",
    },
    "mistral": {
        TaskType.REASONING: "mistral-large-3",
        TaskType.FAST_RESPONSE: "mistral-large-3",
        TaskType.CODING: "mistral-large-3",
        TaskType.CREATIVE: "mistral-large-3",
        TaskType.ANALYSIS: "mistral-large-3",
        TaskType.PLANNING: "mistral-large-3",
        TaskType.AGENT_CONTROL: "mistral-large-3",
        TaskType.GENERAL: "mistral-large-3",
    },
    "deepseek": {
        TaskType.REASONING: "deepseek-v4-pro",
        TaskType.FAST_RESPONSE: "deepseek-v4-flash",
        TaskType.CODING: "deepseek-v4-pro",
        TaskType.CREATIVE: "deepseek-v4-pro",
        TaskType.ANALYSIS: "deepseek-v4-pro",
        TaskType.PLANNING: "deepseek-v4-pro",
        TaskType.AGENT_CONTROL: "deepseek-v4-pro",
        TaskType.GENERAL: "deepseek-v4-pro",
    },
    "qwen": {
        TaskType.REASONING: "qwen3.8-max",
        TaskType.CODING: "qwen3.8-coder",
        TaskType.FAST_RESPONSE: "qwen-flash",
        TaskType.GENERAL: "qwen3.8-max",
        TaskType.ANALYSIS: "qwen3.8-max",
        TaskType.PLANNING: "qwen3.8-max",
        TaskType.AGENT_CONTROL: "qwen3.8-max",
    },
    "zhipu": {
        # 2026-08-27 版本上抬:重档 glm-5.2 → glm-5.3,快档 glm-5.1-flash →
        # glm-5.3-flash。**只换型号,不重排这张表的形状** —— "哪一档该用哪一款"
        # 是另一个判断(例如 5.3-flash 在多数榜上接近 5.3 而价格约为其 1/10,
        # 值不值得让它接管重档),那需要实测,没有在这次顺手做掉。
        TaskType.REASONING: "glm-5.3",
        TaskType.GENERAL: "glm-5.3",
        TaskType.ANALYSIS: "glm-5.3",
        TaskType.CODING: "glm-5.3",
        TaskType.FAST_RESPONSE: "glm-5.3-flash",
        TaskType.CREATIVE: "glm-5.3",
        TaskType.PLANNING: "glm-5.3",
    },
    "zhipu_coding": {
        # 2026-09-06 补。这一家此前**在这张表里一格都没有** —— 上一轮把
        # glm-5.3 / glm-5.3-flash 落进 registry 目录时漏了这一步,于是无论什么
        # 任务都落到 default_model(glm-5.3),而 glm-5.3-flash 登记了却永远选不到。
        #
        # 与 zhipu 那一格同型号、同分工(重档 5.3、快档 5.3-flash):这是同一家的
        # 编码专用端点,不是另一批模型,分工没有理由不一样。
        TaskType.REASONING: "glm-5.3",
        TaskType.FAST_RESPONSE: "glm-5.3-flash",
        TaskType.CODING: "glm-5.3",
        TaskType.CREATIVE: "glm-5.3",
        TaskType.ANALYSIS: "glm-5.3",
        TaskType.PLANNING: "glm-5.3",
        TaskType.AGENT_CONTROL: "glm-5.3",
        TaskType.GENERAL: "glm-5.3",
    },
    "minimax": {
        # 对齐 PROVIDER_REGISTRY['minimax'].models(大小写敏感的官方 id):
        # 此前用小写 "minimax-m2.7"(registry 里根本没有此拼写)→ 请求即 404。
        # 重档 MiniMax-M3(default),快档 MiniMax-M2.7。
        TaskType.REASONING: "MiniMax-M3",
        TaskType.FAST_RESPONSE: "MiniMax-M2.7",
        TaskType.CODING: "MiniMax-M3",
        TaskType.CREATIVE: "MiniMax-M3",
        TaskType.ANALYSIS: "MiniMax-M3",
        TaskType.PLANNING: "MiniMax-M3",
        TaskType.AGENT_CONTROL: "MiniMax-M3",
        TaskType.GENERAL: "MiniMax-M2.7",
    },
    "step": {
        # 2026-09-29:step-5-preview(旗舰 agentic 推理,1M 上下文)接进推理、分析、规划、
        # 智能体这四格 —— 都是"越强越值"的活;日常与编码仍用便宜的 flash。
        TaskType.REASONING: "step-5-preview",
        TaskType.FAST_RESPONSE: "step-3.7-turbo",
        TaskType.CODING: "step-3.7-flash",
        TaskType.CREATIVE: "step-3.7-flash",
        TaskType.ANALYSIS: "step-5-preview",
        TaskType.PLANNING: "step-5-preview",
        TaskType.AGENT_CONTROL: "step-5-preview",
        TaskType.GENERAL: "step-3.7-flash",
    },
    "mimo": {
        TaskType.REASONING: "mimo-v2.5-pro",
        TaskType.FAST_RESPONSE: "mimo-v2.5-lite",
        TaskType.CODING: "mimo-v2.5-pro",
        TaskType.CREATIVE: "mimo-v2.5-pro",
        TaskType.ANALYSIS: "mimo-v2.5-pro",
        TaskType.PLANNING: "mimo-v2.5-pro",
        TaskType.AGENT_CONTROL: "mimo-v2.5-pro",
        TaskType.GENERAL: "mimo-v2.5-pro",
    },
    "moonshot": {
        # Kimi K2 系取代老 moonshot-v1-*:k2.6=最新最强(代码/agent);
        # k2.5=原生多模态 256K 长上下文(2026-01 开源权重)。
        TaskType.GENERAL: "kimi-k3",
        TaskType.CODING: "kimi-k3",
        TaskType.ANALYSIS: "kimi-k2.6",
        TaskType.FAST_RESPONSE: "kimi-k2.6",
    },
    "agnes": {
        # 免费全模态,默认走 2.5-flash;直连路径据此解析出具体模型串。
        TaskType.FAST_RESPONSE: "agnes-2.5-flash",
        TaskType.GENERAL: "agnes-2.5-flash",
    },
    "openrouter": {
        # 聚合器,"auto" 让 OpenRouter 自选底层模型。
        TaskType.ANALYSIS: "openrouter/auto",
        TaskType.GENERAL: "openrouter/auto",
    },
    "perplexity": {
        TaskType.REASONING: "sonar-deep-research",
        TaskType.ANALYSIS: "sonar-pro",
        TaskType.GENERAL: "sonar-pro",
    },
    "groq": {
        TaskType.FAST_RESPONSE: "llama-3.3-70b-versatile",
        TaskType.GENERAL: "llama-3.3-70b-versatile",
    },
    "ollama": {
        TaskType.REASONING: "gemma4:12b",
        TaskType.FAST_RESPONSE: "gemma4:e4b",
        TaskType.CODING: "gemma4:12b",
        TaskType.CREATIVE: "gemma4:12b",
        TaskType.ANALYSIS: "gemma4:26b",
        TaskType.PLANNING: "gemma4:26b",
        TaskType.AGENT_CONTROL: "gemma4:12b",
        TaskType.GENERAL: "gemma4:e4b",
    },
    "hf_local": {
        TaskType.REASONING: "Qwen/Qwen2.5-14B-Instruct",
        TaskType.FAST_RESPONSE: "Qwen/Qwen2.5-3B-Instruct",
        TaskType.CODING: "Qwen/Qwen2.5-Coder-14B-Instruct",
        TaskType.CREATIVE: "Qwen/Qwen2.5-14B-Instruct",
        TaskType.ANALYSIS: "Qwen/Qwen2.5-14B-Instruct",
        TaskType.PLANNING: "Qwen/Qwen2.5-14B-Instruct",
        TaskType.AGENT_CONTROL: "Qwen/Qwen2.5-14B-Instruct",
        TaskType.GENERAL: "Qwen/Qwen2.5-14B-Instruct",
    },
}


# ───────────────────── 提供商适配器 ─────────────────────


class ProviderCircuitBreaker:
    """
    提供商级别断路器

    状态：CLOSED → OPEN → HALF_OPEN → CLOSED
    - CLOSED: 正常调用
    - OPEN: 连续失败达到阈值，拒绝调用，等待恢复
    - HALF_OPEN: 恢复期，允许少量试探性调用
    """

    def __init__(
        self, name: str, failure_threshold: int = 5, recovery_timeout: float = 60.0, half_open_max_calls: int = 2
    ):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.half_open_max_calls = half_open_max_calls

        self._consecutive_failures = 0
        self._state = "closed"  # closed, open, half_open
        self._last_failure_time = 0.0
        self._half_open_calls = 0

    @property
    def state(self) -> str:
        if self._state == "open":
            # 检查是否应该进入半开状态
            if time.time() - self._last_failure_time >= self.recovery_timeout:
                self._state = "half_open"
                self._half_open_calls = 0
                logger.info(f"断路器 [{self.name}] OPEN → HALF_OPEN (尝试恢复)")
        return self._state

    def allow_request(self) -> bool:
        """是否允许请求通过"""
        s = self.state
        if s == "closed":
            return True
        if s == "half_open":
            return self._half_open_calls < self.half_open_max_calls
        return False  # open

    def record_success(self):
        """记录成功调用"""
        if self._state == "half_open":
            self._consecutive_failures = 0
            self._state = "closed"
            logger.info(f"断路器 [{self.name}] HALF_OPEN → CLOSED (恢复成功)")
        else:
            self._consecutive_failures = 0

    def record_failure(self):
        """记录失败调用"""
        self._consecutive_failures += 1
        self._last_failure_time = time.time()

        if self._state == "half_open":
            self._half_open_calls += 1
            if self._half_open_calls >= self.half_open_max_calls:
                self._state = "open"
                logger.warning(f"断路器 [{self.name}] HALF_OPEN → OPEN (恢复失败)")
        elif self._consecutive_failures >= self.failure_threshold:
            self._state = "open"
            logger.warning(f"断路器 [{self.name}] CLOSED → OPEN " f"(连续 {self._consecutive_failures} 次失败)")

    def to_dict(self) -> Dict:
        return {
            "state": self.state,
            "consecutive_failures": self._consecutive_failures,
            "failure_threshold": self.failure_threshold,
            "recovery_timeout": self.recovery_timeout,
        }


# 四条传输的适配器在 core/llm_adapters.py。同样原样再导出。
from core.llm_adapters import (  # noqa: E402,F401  —— 重新导出,给既有 import 用
    AnthropicAdapter,
    BaseProviderAdapter,
    OllamaAdapter,
    OpenAIAdapter,
    ResponsesAdapter,
)

_ADAPTER_BY_PROTOCOL: Dict[str, type] = {
    "openai": OpenAIAdapter,
    "anthropic": AnthropicAdapter,
    "ollama": OllamaAdapter,
}

# 兼容:老代码/外部若按名取适配器类,仍可用(全部收敛到真实类,不再指向空壳)。
ADAPTER_MAP = {
    "openai": OpenAIAdapter,
    "anthropic": AnthropicAdapter,
    "google": OpenAIAdapter,
    "xai": OpenAIAdapter,
    "meta": OpenAIAdapter,
    "mistral": OpenAIAdapter,
    "agnes": OpenAIAdapter,
    "deepseek": OpenAIAdapter,
    "qwen": OpenAIAdapter,
    "zhipu": OpenAIAdapter,
    "minimax": OpenAIAdapter,
    "step": OpenAIAdapter,
    "mimo": OpenAIAdapter,
    "moonshot": OpenAIAdapter,
    "perplexity": OpenAIAdapter,
    "groq": OpenAIAdapter,
    "openrouter": OpenAIAdapter,
    "ollama": OllamaAdapter,
    "hf_local": OpenAIAdapter,
}

# ───────────────────────────────────────────────────────────────────────────
# L1 声明式提供商注册表(单一属主)
# ───────────────────────────────────────────────────────────────────────────
# 此前 _discover_providers 里 15 个云端提供商各是一段几乎一字不差的 16 行复制
# (key=_get_key(); if key: cfg=ProviderConfig(...); adapters[x]=XAdapter(cfg))。
# 现把"给个 key 就注册"的标准 OpenAI/Anthropic 兼容提供商全部收敛成【一张数据表】,
# _register_from_registry() 从表循环派生 —— 新增提供商 = 表里加一行。
#
# 特殊发现逻辑(本地探测/动态模型列表)的 ollama / hf_local / oneapi 不入表,仍走
# 各自的专门发现分支。
#
# 字段(name/env_key/base_url/models/default_model/cost_in/cost_out 必填,其余可省):
#   protocol   "openai"(默认) | "anthropic" —— 决定用哪个适配器
#   alt_env    备用环境变量名列表(如 qwen 的 DASHSCOPE_API_KEY、google 的 GEMINI_API_KEY)
#   base_env / base_key  用环境变量 / Dashboard 短键覆盖 base_url(openai 的 OPENAI_API_BASE)
#   alt_base_urls  这家**官方自己的**其它同构端点(如智谱国内 open.bigmodel.cn /
#              海外 api.z.ai)。它不参与选路 —— 请求永远发往 base_url 或被显式
#              覆盖后的地址。它唯一的作用是让 core.egress_guard 的白名单推导也
#              认这些主机:否则用户按注释把 base_env 指到官方海外端点,enforce 档
#              会把一次完全正当的调用拦死。**只写官方地址**,中转/relay 不属于
#              这里 —— 那些要用户自己进 GALAXY_EGRESS_ALLOW,那一步的显式性正是
#              这道闸的价值所在。
#   extra      透传给 ProviderConfig 的其它非默认字段(multimodal / supports_tools /
#              supports_vision / max_tokens 等)
# ── 厂商/型号表已搬到 core/provider_registry.py ────────────────────────────
# 搬走的理由见那个文件的开头:这张表的价值有一半在核实出处的注释里,四百多行
# 全长在路由器文件里会把复杂度门顶红,而路由器该管的是「怎么选」不是「有哪些」。
# 这里保留 re-export —— 仓库里既有的 `from core.multi_llm_router import
# PROVIDER_REGISTRY` 全部照常可用,不制造一次无谓的全仓改名。
from core.provider_registry import PROVIDER_REGISTRY  # noqa: E402  (模块级常量,位置随原表)

# PR-515 / GAP-512-009: MultiLLMRouter is the MODEL SELECTION AUTHORITY
# (distinct from CommandRouter's COMMAND_ORCHESTRATION_AUTHORITY).
MODEL_SELECTION_AUTHORITY_INTEGRATED: str = (
    "MULTI_LLM_ROUTER::MODEL_SELECTION_AUTHORITY_INTEGRATED_V1: "
    "core/multi_llm_router.py is the canonical model-selection authority "
    "for multi-model provider selection.  "
    "This is NOT command orchestration authority — that belongs to "
    "core.command_router.CommandRouter.  "
    "PR-515 CriticalPathHarness records model-selection decisions."
)

# DEPRECATED-COMPAT: old name retained for backward compatibility.
# Use MODEL_SELECTION_AUTHORITY_INTEGRATED for new code.
CRITICAL_PATH_ROUTING_AUTHORITY_INTEGRATED: str = MODEL_SELECTION_AUTHORITY_INTEGRATED


# ── 本地 OpenAI 兼容服务的「泳道」──────────────────────────────────────────────
#: 本地可以同时有**不止一台** OpenAI 兼容服务，而且它们伺候的不是同一只手。
#:
#: 原来这里只认一台（``GALAXY_LOCAL_OPENAI_URL`` → provider ``local_openai``），
#: 那是按"核显上跑感知位"这一个场景写的。可 C/D 档本来就是双模型：感知位在核显、
#: 推理位在独显，**两块加速器、两台服务、两套协议端点**。只留一个槽位的后果是
#: 二选一 —— 接了核显那台，独显那台就没有地方填地址；反过来也一样。
#:
#: 每条泳道的差别不只是地址，还有**它自己的事实**：
#:
#: * 感知位那台要看要听（``supports_vision/audio``），推理位那台是纯文本 ——
#:   两个推理位候选（``qwen3.6:35b-a3b`` / ``agents-a1:35b-a3b``）的 caps 里
#:   ``vision`` 与 ``audio`` 都是 False。给推理位标上"能看"，能力聚合会把"看"
#:   算到它头上，于是协商层不挂视觉通道 —— 现场表现是"它说自己能看，可什么都
#:   看不见"。
#: * 硬件档不同：核显是 ``gpu_quantized``（比独显满血弱但仍是本地），独显那台
#:   是 ``gpu_full``。这一栏进 ``local_reasoning_quality_tier`` 那条路，判错了
#:   会让"写代码优先用强模型"把活派错地方。
#: * 量化档不同：核显侧惯例是 q4；FreeToken 这类引擎发的是 FP8/NVFP4/BF16 或它
#:   自己的 FTW 格式，**没有一个是 q4**。所以推理位这条如实填 ``"none"``
#:   （``ProviderConfig.quantization`` 自己的"没声明"值），不编一个。
_LOCAL_OPENAI_LANES: List[Dict[str, Any]] = [
    {
        "provider": "local_openai",
        "env_prefix": "GALAXY_LOCAL_OPENAI",
        "hardware_tier": "gpu_quantized",
        "multimodal": True,
        "supports_vision": True,
        "supports_audio": True,
        "quantization": "q4",
        "what": "感知位/核显侧(llama.cpp SYCL·Vulkan 或 OpenVINO Model Server)",
    },
    {
        "provider": "reasoning_openai",
        "env_prefix": "GALAXY_REASONING_OPENAI",
        "hardware_tier": "gpu_full",
        # 推理位是纯文本 —— 与目录里两个推理位候选的 caps 一致，见上面的说明。
        "multimodal": False,
        "supports_vision": False,
        "supports_audio": False,
        "quantization": "none",
        "what": "推理位/独显侧(FreeToken 的 ft serve、vLLM、llama.cpp server CUDA)",
    },
]


#: 已经就"点了名却没登记"这件事说过话的 provider。只为**不刷屏**,不参与任何判断。
_RESPONSES_REFUSED: set = set()


#: 特殊发现分支读的键。这几家不走 PROVIDER_REGISTRY(它们要么要探测本机、要么
#: 型号表是动态问来的),所以它们的键推导不出来,只能列在这儿。
#:
#: 加一条的判据只有一个:**这个键的值变了之后,``_auto_discover_providers()``
#: 会注册出不一样的东西吗**。会,就列进来;不会,就别列 —— 这份名单越长,
#: 保存配置时被无谓触发的刷新就越多。
_EXTRA_REGISTRATION_KEYS: Tuple[str, ...] = (
    "OLLAMA_URL",  # 本机 Ollama 的地址
    "OLLAMA_MODEL",  # 选中的主脑 → 决定 default_model
    "ONEAPI_URL",  # OneAPI 网关
    "ONEAPI_API_KEY",
    "GALAXY_LOCAL_OPENAI_URL",  # 本地 OpenAI 兼容服务(llama.cpp server / OVMS)
    "GALAXY_LOCAL_OPENAI_KEY",
    "GALAXY_LOCAL_OPENAI_MODEL",
    "GALAXY_LOCAL_OPENAI_SERVES",
    "GALAXY_REASONING_OPENAI_URL",  # 推理位那台
    "GALAXY_REASONING_OPENAI_KEY",
    "GALAXY_REASONING_OPENAI_MODEL",
    "GALAXY_REASONING_OPENAI_SERVES",
    "HF_API_TOKEN",  # HuggingFace 本地模型那一支
)


def keys_that_change_registration() -> frozenset:
    """改了之后**路由器必须重新注册**的键 —— 唯一权威,给保存配置那一步用。

    以前那一步的判据是 ``category == "llm"``。它挡住了一件真事:``OLLAMA_URL``、
    ``GALAXY_LOCAL_OPENAI_URL``、``GALAXY_REASONING_OPENAI_URL`` 这些**注册时才读**
    的键,分类是 ``agent``,于是在设置页填完保存成功、值也落盘了,**路由器却不会
    重新注册这一家**,要重启进程才生效 —— 而面板一个字都不说。同一家 Ollama,
    改型号(``OLLAMA_MODEL``,llm 类)会刷新、改地址(``OLLAMA_URL``,agent 类)不会,
    自己跟自己都不一致。

    分类是给**人看的**(设置页按"人想干什么"分九类),它回答不了"这个键会不会
    影响注册"。所以这里按后者直接列,并且**大部分是从 PROVIDER_REGISTRY 推导的** ——
    新加一家厂商不必回来改这份名单,它自己就在里面了。
    """
    from core.provider_registry import PROVIDER_REGISTRY as _REG

    keys = set(_EXTRA_REGISTRATION_KEYS)
    for entry in _REG:
        for field in ("env_key", "base_env"):
            if entry.get(field):
                keys.add(entry[field])
        keys.update(entry.get("alt_env") or ())
    return frozenset(keys)


def _responses_opt_in() -> frozenset:
    """哪几家被用户点名走 Responses 传输。

    来源是 ``GALAXY_RESPONSES_PROVIDERS``(逗号分隔的 provider 名),面板上
    「智能体与模型」那一类里可以填。**每次都重读**:设置面改完就生效,不必重启 ——
    改了要重启才算数、而界面上又不说,是另一种"看起来接上了,其实没有"。

    这个键存在的理由:registry 里 deepseek / meta / openai 都核实过讲 Responses,
    但除了 gpt-6-astra 那条怪癖以外,原先**没有任何一条路能走到那条传输上** ——
    声明摆在那里却一处也到不了,和没声明没区别。
    """
    raw = os.environ.get("GALAXY_RESPONSES_PROVIDERS", "") or ""
    return frozenset(n.strip().lower() for n in raw.split(",") if n.strip())


class MultiLLMRouter:
    """
    多 LLM 智能路由器

    功能：
    - 自动发现已配置的提供商（通过环境变量）
    - 根据任务类型智能选择提供商和模型
    - 故障转移：如果首选提供商失败，自动尝试下一个
    - 延迟跟踪和健康检查
    - 统一的调用接口
    """

    def __init__(self):
        self.providers: Dict[str, ProviderConfig] = {}
        self.adapters: Dict[str, BaseProviderAdapter] = {}
        self.circuit_breakers: Dict[str, ProviderCircuitBreaker] = {}
        self.call_history: List[Dict] = []
        self._lock = asyncio.Lock()
        # PR86: 最近一次路由决策（供 OpenClawd 日志使用）
        self._last_provider: str = ""
        self._last_model: str = ""
        self._discover_providers()
        # 为每个提供商创建断路器
        for name in self.providers:
            self.circuit_breakers[name] = ProviderCircuitBreaker(name)

    def _get_key(self, key_name: str) -> str:
        """配置优先级: Dashboard > CredentialVault > ENV（PR86）

        key_name 是内部短 provider 名(如 "deepseek")，与 .env/os.environ 里的
        真实长名(如 "DEEPSEEK_API_KEY")不是一回事——见模块级
        _PROVIDER_ENV_KEY_MAP 顶部注释：之前三层查找全部只按短名查，从未真正
        从 .env/环境变量取到过值。这里同时尝试短名(保留，兼容任何显式按短名
        写入 Dashboard/Vault 的历史数据)和真实长名(修复 .env/环境变量这条路)。
        """
        real_env_key = _PROVIDER_ENV_KEY_MAP.get(key_name, key_name)
        # 1. Dashboard 配置（最高优先级）— 通过 UnifiedConfig 获取
        try:
            from core.unified_config import config as _cfg

            # Dashboard 将 API keys 存储在 llm.providers.<name>.api_key 路径
            val = _cfg.get(f"llm.providers.{key_name}.api_key", "")
            if not val:
                val = _cfg.get(f"api_keys.{key_name}", "")
            if not val and real_env_key != key_name:
                # 修复:.env/UnifiedConfig._load_env() 按真实长名(小写)存储，
                # 短名从未命中过——补上按长名查询。
                val = _cfg.get(f"api_keys.{real_env_key}", "")
            if val and not str(val).lower().startswith(PLACEHOLDER_PREFIXES):
                return str(val)
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        # 2. CredentialVault
        try:
            from core.credential_vault import get_vault

            val = get_vault().get_credential(key_name, actor="llm_router")
            if val:
                return val
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        # 3. 环境变量（兜底）—— 修复:优先用真实长名查(.env/系统环境变量都是
        # 这个约定)，短名查询保留作最后兜底(不改变既有行为)。同样要过滤占位符
        # (.env.example 里未编辑的模板值,如 "your_deepseek_api_key_here"),否则
        # 这条兜底路径会把模板文字当真密钥返回,provider 照样被注册、真实调用
        # 必然认证失败。
        val = os.environ.get(real_env_key, "")
        if val and not val.lower().startswith(PLACEHOLDER_PREFIXES):
            return val
        val = os.environ.get(key_name.upper() if "_" in key_name else key_name, "")
        if val and not val.lower().startswith(PLACEHOLDER_PREFIXES):
            return val
        return ""

    @staticmethod
    def _normalize_base_url(raw: str) -> str:
        """确保 URL 带 http(s):// 协议头。

        真机复现过:用户在面板「模型」tab 填 OLLAMA_URL/ONEAPI_URL 时只填了
        host:port(如 "localhost:11434"),没带协议头。这个值不做任何校验就被
        原样存进 base_url,直到实际发起请求时 httpx 才会炸
        ``InvalidURL: Request URL is missing an 'http://' or 'https://' protocol.``——
        用户看到的只是一句"LLM 调用失败",完全不知道是哪个字段少打了几个字符。
        这里在读到手动配置的 URL 时统一兜底补全协议头，而不是要求每个调用点
        都自己记得判断。
        """
        raw = (raw or "").strip()
        if raw and not raw.startswith(("http://", "https://")):
            raw = f"http://{raw}"
        return raw

    @staticmethod
    def _internal_hf_adapter_alive(base_url: str) -> bool:
        """探测 hf_local 内部适配服务是否真的在监听(见 _discover_providers)。"""
        try:
            import httpx

            root = base_url.split("/v1/")[0]
            httpx.get(root, timeout=1.0)
            return True
        except Exception:
            return False

    @staticmethod
    def _probe_openai_compatible(base_url: str) -> List[str]:
        """探 OpenAI 兼容服务是否在监听,并把它**实际托管**的模型 id 拿回来。

        探不到就返回空表 → 调用方不注册这个 provider。理由与 hf_local 那处同源:
        注册一个没人监听的端点，偏好列表命中它时拿到的是连接失败，而不是继续往
        下一个 provider 退 —— 静默变成"模型探测失败"，看不出根因是端点根本没起。

        顺带解决"模型 id 得手填"的问题:llama.cpp server 与 OpenVINO Model Server
        都实现了 ``GET /v1/models``,直接问它托管的是什么,比让用户抄一遍准。
        """
        try:
            import httpx

            r = httpx.get(f"{base_url}/models", timeout=2.0)
            if r.status_code != 200:
                return []
            data = r.json().get("data", [])
            return [str(m.get("id", "")).strip() for m in data if str(m.get("id", "")).strip()]
        except Exception as exc:  # noqa: BLE001
            logger.debug("本地 OpenAI 兼容服务探测失败(%s): %s", base_url, exc)
            return []

    def _register_local_openai(self) -> None:
        """把本地那几台 OpenAI 兼容服务注册进来 —— 每条泳道一台。

        为什么不写新后端:``VLLMBackend`` 名字叫 vllm,实质是**通用 OpenAI 兼容
        客户端**(只往 ``{base_url}/v1/chat/completions`` 发)。llama.cpp server 的
        SYCL / Vulkan 后端、OpenVINO Model Server、FreeToken 的 ``ft serve``
        都讲同一套协议,起一个服务、把地址填进来即可,``BACKEND_REGISTRY``
        一个字不用加。

        (原打算走 IPEX-LLM,查下来那条路是死的:``intel/ipex-llm`` README 第一行
        是 THIS PROJECT IS ARCHIVED,并注明"已被识别为存在已知安全问题";社区 fork
        的验证模型列表停在 Qwen2.5 / MiniCPM-o-2.6,认不了新架构。)

        泳道见 :data:`_LOCAL_OPENAI_LANES`。**没配地址的泳道整段空转**,所以只填
        了 ``GALAXY_LOCAL_OPENAI_URL`` 时行为与加泳道之前逐字节一致。
        """
        for lane in _LOCAL_OPENAI_LANES:
            self._register_one_local_openai(lane)

    @staticmethod
    def _lane_caps(lane: Dict[str, Any], served_id: str, declared: str) -> Tuple[bool, bool, bool]:
        """这台服务**能不能看/听** —— 目录里查得到就照目录，查不到才用泳道默认值。

        返回 ``(multimodal, vision, audio)``。

        为什么不能写死
        ==============
        泳道只知道"这台服务大概跑在哪块加速器上",不知道"它装的是哪个模型"。而
        能看能听是**模型**的属性:同一条泳道上,MiniCPM-o 4.5 能看能听、
        qwen3.6:35b-a3b 一个都不能。

        写死的后果不是小事:``core/llama_server.py`` 起的是带 ``--n-cpu-moe`` 的
        **推理位**服务、导出的正是 ``GALAXY_LOCAL_OPENAI_URL``,而那条泳道此前
        硬编码 ``multimodal=True`` —— 于是一台 35B-A3B 纯文本服务在路由眼里声称
        能看能听。``route_multimodal_first`` 与 ``_pool`` 两处都拿 ``multimodal``
        做候选过滤,带图的请求因此可以被投到它身上,现场表现是"图发过去了,回的
        却像没看见"。

        而这件事**根本不需要猜**:服务伺候的是哪个型号是知道的 —— 要么用户用
        ``{前缀}_SERVES`` 声明过,要么它自报的 id 本身就是目录里的 tag。查一次目录
        就有真的 caps。与 ``effective_weight_mb``、``context_measurements`` 同一个
        立场:**声明的假设 vs 登记过的事实,事实优先**。

        查不到就退回泳道默认值 —— 那是"不知道装的是什么"时的保守假设,不是事实,
        所以只在最后一步用。
        """
        default = (bool(lane["multimodal"]), bool(lane["supports_vision"]), bool(lane["supports_audio"]))
        try:
            from core.model_catalog import exact_model, get_model  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001 — 目录问不出来就用泳道默认值
            logger.debug("目录不可用,泳道能力按默认值: %s", exc)
            return default

        for tag in (declared, served_id):
            if not tag:
                continue
            spec = exact_model(tag) or get_model(tag)
            if spec is None:
                continue
            caps = spec.caps
            vision = bool(getattr(caps, "vision", False))
            audio = bool(getattr(caps, "audio_in", False) or getattr(caps, "audio_out", False))
            logger.info(
                "泳道 %s 的能力按目录条目 %s 定:看=%s 听/说=%s(泳道默认值是 %s)",
                lane["provider"],
                spec.tag,
                vision,
                audio,
                default,
            )
            return (vision or audio, vision, audio)

        # 认不出装的是什么 —— 退回泳道默认值，但**说出来**。
        #
        # 这一步是保留现状(默认值就是此前写死的那几个)，不是"确认它能看"。而
        # 默认值往"能看"那边偏是危险的一侧:声称有、实际没有 → 图发过去、回的却
        # 像没看见;声称没有、实际有 → 落到另一个 provider，答案照样出得来。
        # 所以这里不静默 —— 真实生产者(core/llama_server.py、
        # scripts/setup_reasoning_slot.py)都会写 SERVES，走到这一步说明是手工配的。
        if default[0]:
            logger.warning(
                "泳道 %s 认不出服务托管的 %r 是目录里哪个型号，暂按泳道默认值当作"
                "**能看能听**处理 —— 若它其实是纯文本模型，带图的请求会被投到它身上。"
                "用 %s_SERVES 声明它伺候的是哪个目录 tag 即可消除这次猜测。",
                lane["provider"],
                served_id or declared,
                lane["env_prefix"],
            )
        return default

    def _register_one_local_openai(self, lane: Dict[str, Any]) -> None:
        """注册一条泳道;地址没配、或服务不应答 ``/v1/models`` 就不注册。"""
        prefix = lane["env_prefix"]
        provider = lane["provider"]
        raw = os.environ.get(f"{prefix}_URL", "").strip()
        if not raw:
            return
        base = raw.rstrip("/")
        if not base.startswith(("http://", "https://")):
            base = f"http://{base}"
        if not base.endswith("/v1"):
            base = f"{base}/v1"

        served = self._probe_openai_compatible(base)
        if not served:
            logger.info(
                "本地 OpenAI 兼容服务(%s · %s)未响应 /models —— 不注册,偏好列表自然跳过它",
                base,
                lane["what"],
            )
            return

        # 显式指定优先(用户可能在一个服务上托管多个模型);否则用它自报的第一个。
        want = os.environ.get(f"{prefix}_MODEL", "").strip()
        default_model = want if want in served else served[0]
        if want and want != default_model:
            logger.warning(
                "%s_MODEL=%r 不在服务 %s 托管的模型里(%s),改用 %r",
                prefix,
                want,
                base,
                ", ".join(served),
                default_model,
            )

        caps = self._lane_caps(lane, default_model, os.environ.get(f"{prefix}_SERVES", "").strip())

        cfg = ProviderConfig(
            name=provider,
            # 留空即"这台服务不开鉴权" —— 适配器据此不带 Authorization 头。
            # 早先这里塞过一个 "not-needed" 占位符,那是在绕开适配器的空值缺陷,
            # 而不是在描述事实;缺陷已在 OpenAIAdapter 里修掉,这里如实留空。
            api_key=os.environ.get(f"{prefix}_KEY", "").strip(),
            base_url=base,
            models=served,
            default_model=default_model,
            supports_tools=True,
            supports_json_mode=False,
            multimodal=caps[0],
            env_key=f"{prefix}_URL",
            source_type="local",
            # 硬件档/模态/量化都由泳道给 —— 核显那台和独显那台不是同一种东西,
            # 见 _LOCAL_OPENAI_LANES 的说明。
            hardware_tier=lane["hardware_tier"],
            supports_vision=caps[1],
            supports_audio=caps[2],
            quantization=lane["quantization"],
        )
        self.providers[provider] = cfg
        self.adapters[provider] = OpenAIAdapter(cfg)
        logger.info(
            "本地 OpenAI 兼容服务已注册: %s = %s (%d 个模型, 默认 %s) · %s",
            provider,
            base,
            len(served),
            default_model,
            lane["what"],
        )

    def _register_from_registry(self) -> None:
        """L1:从 PROVIDER_REGISTRY 循环注册标准 OpenAI/Anthropic 兼容提供商。

        等价于此前 15 段复制粘贴的发现逻辑,单一属主:
        - key 优先级:_get_key(短名) > env_key > alt_env 里的备用变量;
        - key 为空或以 "your-" 占位符开头则跳过该提供商;
        - base_url 允许被 base_key(Dashboard 短键)或 base_env(环境变量)覆盖,
          两者都空则用表里的默认 base_url;
        - 按 protocol 选适配器(openai/anthropic),extra 里的字段透传给 ProviderConfig。
        """
        for spec in PROVIDER_REGISTRY:
            name = spec["name"]
            key = self._get_key(name)
            if not key:
                for envk in [spec["env_key"], *spec.get("alt_env", [])]:
                    key = os.environ.get(envk, "")
                    if key:
                        break
            if not key or key.lower().startswith(PLACEHOLDER_PREFIXES):
                continue
            base = spec["base_url"]
            base_key = spec.get("base_key")
            base_env = spec.get("base_env")
            if base_key or base_env:
                override = self._get_key(base_key) if base_key else ""
                _source = "panel" if override else ""
                if not override and base_env:
                    override = os.environ.get(base_env, "")
                    _source = "env" if override else _source
                # 覆盖生效与否收口在一处:改掉这个地址,api_key 与每一次对话的全文
                # 都会照常发往新地址,而一切看起来都正常工作。判据见
                # core/endpoint_admission.py(默认仍放行——中转是主流用法——
                # 但会留痕并出现在诊断面上;真正的拦截由 egress_guard 承担)。
                from core.endpoint_admission import resolve_base_url  # noqa: PLC0415

                base = resolve_base_url(name, base, override or "", source=_source)
            cfg = ProviderConfig(
                name=name,
                api_key=key,
                base_url=base,
                models=list(spec["models"]),
                default_model=spec["default_model"],
                cost_per_1k_input=spec["cost_in"],
                cost_per_1k_output=spec["cost_out"],
                env_key=spec["env_key"],
                **spec.get("extra", {}),
            )
            self.providers[name] = cfg
            adapter_cls = _ADAPTER_BY_PROTOCOL.get(spec.get("protocol", "openai"), OpenAIAdapter)
            self.adapters[name] = adapter_cls(cfg)

    def _discover_providers(self):
        """从配置源自动发现并注册提供商（Dashboard > ENV > defaults）（PR86）"""

        # L1:标准 OpenAI/Anthropic 兼容提供商全部从 PROVIDER_REGISTRY 循环派生
        self._register_from_registry()

        # 本地 OpenAI 兼容服务(Intel 核显侧的 llama.cpp SYCL/Vulkan 或 OpenVINO
        # Model Server)。没配 GALAXY_LOCAL_OPENAI_URL 时整段是空转,不影响任何现状。
        self._register_local_openai()

        # Ollama (local) — PR-HA: upgraded to first-class multimodal-capable local provider
        ollama_url = self._normalize_base_url(self._get_key("ollama"))
        if not ollama_url:
            ollama_url = self._normalize_base_url(os.environ.get("OLLAMA_URL", ""))
        ollama_default_url = "http://localhost:11434"
        if not ollama_url:
            # 尝试默认地址
            try:
                import httpx

                r = httpx.get(f"{ollama_default_url}/api/tags", timeout=2.0)
                if r.status_code == 200:
                    ollama_url = ollama_default_url
            except Exception as exc:
                # 这是"没配 Ollama 地址,顺手试一下默认端口"——试不通是**最常见的
                # 正常情况**(压根没装 Ollama),不是故障。
                #
                # 这里原本是一句 `WARNING | Exception suppressed: [Errno 111]
                # Connection refused`:没有主语、没有说在探什么、也没说不通会怎样,
                # 而且是 WARNING 级。真跑实测里它就夹在启动日志中间,看着像出事了,
                # 实际上 Phase 0 早就明明白白报过"⚠ Ollama 未安装"。
                # 噪声混在真问题里,比没有日志更糟。
                logger.debug(
                    "本机没有 Ollama 在默认地址 %s 上应答(%s)——没配 OLLAMA_URL 时这属正常," "跳过本地 Ollama 提供商。",
                    ollama_default_url,
                    exc,
                )
        if ollama_url and not ollama_url.lower().startswith(PLACEHOLDER_PREFIXES):
            # 检测 Ollama 实际可用的模型（包括 VLM）
            detected_models = ["gemma4:12b", "gemma4:e4b"]
            try:
                import httpx

                r = httpx.get(f"{ollama_url}/api/tags", timeout=3.0)
                if r.status_code == 200:
                    detected_models = [m["name"] for m in r.json().get("models", [])]
                    if not detected_models:
                        detected_models = ["gemma4:12b"]
            except Exception as exc:
                logger.warning("Exception suppressed: %s", exc)

            # AI 主脑：用户在启动时选定的模型(OLLAMA_MODEL，见 core.model_selection)作为默认主脑。
            # 把它提到 models 列表最前并设为 default_model；未设置则回退第一个已安装模型。
            _main_brain = os.environ.get("OLLAMA_MODEL", "").strip()
            if _main_brain:
                _norm = lambda s: s.split(":")[0]  # noqa: E731
                if not any(m == _main_brain or _norm(m) == _norm(_main_brain) for m in detected_models):
                    detected_models = [_main_brain] + detected_models
                else:
                    detected_models = sorted(
                        detected_models,
                        key=lambda m: 0 if (m == _main_brain or _norm(m) == _norm(_main_brain)) else 1,
                    )
            _default_model = _main_brain or (detected_models[0] if detected_models else "gemma4:e2b")

            cfg = ProviderConfig(
                name="ollama",
                api_key="",
                base_url=ollama_url,
                models=detected_models,
                default_model=_default_model,
                supports_tools=True,
                supports_json_mode=True,
                multimodal=True,  # PR-HA: Ollama now marked multimodal-capable
                env_key="OLLAMA_URL",
                # PR-HA: 新增字段
                source_type="local",
                hardware_tier="gpu_full",
                supports_vision=True,  # llava / bakllava via Ollama
                supports_audio=False,
                kv_cache_enabled=True,
                prefix_cache_enabled=False,
                quantization="none",  # 由 Ollama 内部管理
            )
            self.providers["ollama"] = cfg
            self.adapters["ollama"] = OllamaAdapter(cfg)

        # HuggingFace Local Models (as independent provider)
        try:
            from core.huggingface_model_manager import (
                ModelFamily,
                get_hf_model_manager,
            )

            hf_mgr = get_hf_model_manager()
            local_llm_models = hf_mgr.list_local_models(family=ModelFamily.LLM)
            hf_base_url = "http://localhost:16201/v1/hf"  # Galaxy internal API
            # hf_local 排在偏好列表里紧跟 ollama 之后(见 PREFERRED_PROVIDER_ORDER)。
            # 这个内部适配服务(:16201)从未被实现过 —— 若仍无条件注册,一旦真的
            # 触发到 hf_local 兜底,连的是一个根本没监听的端口,只会拿到连接失败,
            # 而不是继续往下一个 provider 退——静默变成"看似失败模型探测"。这里
            # 先探一下这个内部端口是否真的活着,不活就不注册,让偏好列表自然跳过它。
            if local_llm_models and self._internal_hf_adapter_alive(hf_base_url):
                hf_model_ids = [m.model_id for m in local_llm_models]
                hf_default = hf_model_ids[0] if hf_model_ids else ""
                cfg = ProviderConfig(
                    name="hf_local",
                    api_key="",
                    base_url=hf_base_url,
                    models=hf_model_ids,
                    default_model=hf_default,
                    supports_tools=True,
                    supports_json_mode=False,
                    multimodal=True,
                    env_key="",
                    source_type="local",
                    hardware_tier="gpu_full",
                    supports_vision=True,
                )
                self.providers["hf_local"] = cfg
                self.adapters["hf_local"] = OpenAIAdapter(cfg)
                logger.info("HF 本地模型提供商已注册: %d 个模型", len(hf_model_ids))
            elif local_llm_models:
                logger.debug(
                    "跳过 hf_local 注册:内部适配服务(%s)未运行,避免偏好列表命中它时"
                    "连接失败(而非正常跳到下一个 provider)",
                    hf_base_url,
                )
        except Exception as exc:
            logger.debug("HF 本地模型提供商注册失败 (非致命): %s", exc)

        # OneAPI fallback
        oneapi_key = self._get_key("oneapi")
        if not oneapi_key:
            # 与 _get_key() 自身的环境变量兜底层(约 1734-1737 行)同一模式:直接
            # os.environ 兜底会绕开 _get_key() 内部已做的 PLACEHOLDER_PREFIXES 过滤,
            # 必须在这里重新过滤一遍,否则 .env.example 里的
            # "your_oneapi_api_key_here" 会被当成真实密钥注册 provider。
            raw = os.environ.get("ONEAPI_API_KEY", "")
            if raw and not raw.lower().startswith(PLACEHOLDER_PREFIXES):
                oneapi_key = raw
        oneapi_url = self._normalize_base_url(self._get_key("oneapi_url"))
        if not oneapi_url:
            oneapi_url = self._normalize_base_url(os.environ.get("ONEAPI_URL", ""))
        if oneapi_key and not oneapi_key.lower().startswith(PLACEHOLDER_PREFIXES) and oneapi_url:
            models = self._discover_oneapi_models(oneapi_url, oneapi_key)
            if models:
                cfg = ProviderConfig(
                    name="oneapi",
                    api_key=oneapi_key,
                    base_url=f"{oneapi_url}/v1",
                    models=models,
                    default_model=models[0],
                    env_key="ONEAPI_API_KEY",
                )
                self.providers["oneapi"] = cfg
                self.adapters["oneapi"] = OpenAIAdapter(cfg)
            else:
                # 2026-09-04:这里原来在问不出型号时**编两个出来**
                # (``default_model=models[0] if models else "gpt-4o"``),于是网关
                # 明明没有 gpt-4o 也照样注册成功、照样进候选池,直到真发请求才失败。
                #
                # 「一个型号都问不出来」与「网关就是空的」是两件事,更与「有 gpt-4o」
                # 是两件事。编一个出来把三者抹成一样,正是本仓最怕的那种:看起来接
                # 上了,其实没有。
                #
                # 现在:不注册,并**大声说**为什么,以及两条出路各是什么。留痕用
                # warning 不用 debug —— 降级不留痕等于没降级。
                #
                # 这条日志**不带地址**。第一版带了(``地址=%s``),CodeQL 判成
                # "clear-text logging of sensitive information" 并且判得对:
                # oneapi_url 是从 ``_get_key()`` 那条凭证解析链上取下来的,而中转
                # 地址真的可能内嵌 ``user:pass@``,也常常是不该进日志的内网主机名。
                # 少一个地址不影响排障 —— 下面已经点名了要检查哪两个环境变量,
                # 而那两个的值就在用户自己手里。
                logger.warning(
                    "OneAPI 配了地址和密钥,但一个型号都问不出来 —— 这一家没有注册,不会参与选路。"
                    "两条出路:①检查 ONEAPI_URL/ONEAPI_API_KEY 是否正确、网关的 /v1/models 是否开放;"
                    "②如果你的网关有意不开放 /v1/models,就在 config/api_config.json 的 "
                    "oneapi.models 里把型号列出来。"
                )

        self._register_user_providers()

        logger.info(
            f"LLM 路由器已初始化（配置优先级: Dashboard > ENV），发现 {len(self.providers)} 个提供商: "
            f"{list(self.providers.keys())}"
        )

    def _pick_adapter(self, provider: str, model: str, tools: Any = None) -> Any:
        """这一轮走哪条传输 —— **唯一的判断处**。

        默认走注册时那条(多数是 chat/completions)。两种情况换到 Responses:

        1. **用户点名了这一家**(``GALAXY_RESPONSES_PROVIDERS`` 里列着它)。
           只对 registry 里**核实过讲 Responses** 的那几家生效;点名一家没声明的
           会被拒并留痕 —— 换过去只会在真发请求那一刻 404,而那时看到的是
           "这家怎么不回话",没人会想到是传输选错了。
        2. **这一轮要用工具,而这个型号的工具只在 Responses 上工作**
           (目前只有 gpt-6-astra,判据在 provider_registry.MODEL_QUIRKS)。

        为什么第 2 条不干脆让那些型号一律走 Responses:本仓的流式消费端是照 chat
        的 delta 写的,Responses 的事件模型完全不同。不带工具的轮次走 chat 能拿到
        流式,换过去就没有了 —— 为一个用不上的能力牺牲每一轮的体感,不划算。
        第 1 条是用户自己权衡后点的名(他要的是 Responses 那套语义),所以照办,
        但**每建一条都说一句它没有流式**,别让人以为是自己机器慢。

        换路要**留痕**:传输换了却没人知道,排查时会对着错的那条路找问题。
        """
        base = self.adapters.get(provider)

        from core.provider_registry import quirks_for, speaks_responses

        if provider in _responses_opt_in():
            if speaks_responses(provider):
                return self._responses_adapter_for(provider, model, base)
            if provider not in _RESPONSES_REFUSED:
                _RESPONSES_REFUSED.add(provider)
                _cfg = self.providers.get(provider)
                if _cfg is not None and getattr(_cfg, "source_type", "") == "user":
                    # 用户自己加的端点不归 registry 管,它的协议在面板那一条上。
                    # 指错地方比不指更糟:人会去翻一个跟他无关的文件。
                    _how = "「我的模型服务」里把这条端点的协议改成 responses"
                else:
                    _how = "先拿到那家的一手文档,把 supports_responses 写进 core/provider_registry.PROVIDER_REGISTRY"
                logger.warning(
                    "GALAXY_RESPONSES_PROVIDERS 里点了「%s」,但它没有登记支持 Responses,"
                    "这一家仍走原来那条传输。要让它走那条路:%s。",
                    provider,
                    _how,
                )
            # 拒了之后**不 return**,继续往下走怪癖那条:那两条判断各管各的,
            # 在这里短路等于让"点错一个名字"顺手关掉另一条本该生效的换路。

        if not tools:
            return base

        if not quirks_for(model).get("needs_responses_for_tools"):
            return base

        return self._responses_adapter_for(provider, model, base)

    #: 实测没有 /responses 的那几家(按地址:重新发现厂商时清空)
    _no_responses: frozenset = frozenset()

    def _model_whose_tools_work(self, provider: str, model: str, tools: Any) -> str:
        """这个地址没有 /responses、而这个型号的工具只在那儿工作 → 换成同一家工具照常能用的型号。

        自己填的 OpenAI 地址多半是中转站,只有 chat/completions:照旧用原型号,要么 404、要么工具被丢掉,办不了事。
        """
        from core.provider_registry import quirks_for

        if not tools or provider not in self._no_responses or not quirks_for(model).get("needs_responses_for_tools"):
            return model
        cfg = self.providers.get(provider)
        table = PROVIDER_MODEL_MAP.get(provider, {})
        options = [table.get(TaskType.AGENT_CONTROL), table.get(TaskType.GENERAL)]
        options += [cfg.default_model, *cfg.models] if cfg is not None else []
        for option in options:
            if option and not quirks_for(option).get("needs_responses_for_tools"):
                return option
        return model

    def _endpoint_lacks_responses(self, provider: str, adapter: Any, exc: Exception) -> bool:
        """这次失败是不是「地址上根本没有 /responses」。是就记住;几个同时在问的,每一个都要答「是」。"""
        if not isinstance(adapter, ResponsesAdapter):
            return False
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status not in (404, 405, 501):
            return False
        if provider not in self._no_responses:
            logger.warning("%s 的地址没有 /responses(HTTP %s):要用工具的轮次改用它家别的型号", provider, status)
        self._no_responses = self._no_responses | {provider}
        return True

    def _responses_adapter_for(self, provider: str, model: str, base: Any) -> Any:
        """拿(必要时建)这一家的 Responses 传输。建不出来就如实退回原来那条。"""
        cfg = self.providers.get(provider)
        if cfg is None:  # pragma: no cover - providers 与 adapters 同步注册
            return base

        key = f"{provider}::responses"
        if key not in self.adapters:
            self.adapters[key] = ResponsesAdapter(cfg)
            logger.info(
                "为 %s 建了一条 Responses 传输(这一轮的型号是 %s)。注意这条路**没有流式** —— "
                "回答会一次性出现,不是逐字。",
                provider,
                model,
            )
        return self.adapters[key]

    def _register_user_providers(self) -> None:
        """把用户在面板上声明的端点注册进来 —— 不改仓库就能加一家。

        与上面那些的区别只有一条:型号表不是我们写死的,是**用户填的或从他的网关
        问来的**。所以这里不做任何"补全"或"猜测",``core.user_providers`` 给什么
        就是什么。

        只注册验过的(``routable_providers()`` 已经筛过)。没验过的留在存储里、
        在面板上显示为未验证,但不进候选池 —— 让一个可能根本不通的端点参与选路,
        失败会推迟到真发请求那一刻,而用户看到的只是"它怎么不回话"。

        id 的唯一性由 ``user_providers.validate_id()`` 在写入时挡住(不准与
        PROVIDER_REGISTRY 的名字重名)。这里再挡一次是因为存储文件可能被手改 ——
        真撞上就跳过并说出来,**绝不覆盖**已注册的直连厂商:那等于把密钥和全部
        对话内容悄悄改道,正是 core/endpoint_admission.py 警告的那条路。
        """
        try:
            from core.user_providers import api_key_for, routable_providers
        except Exception as exc:  # pragma: no cover - 存储层坏掉不该拖垮整个路由器
            logger.debug("用户端点未加载(非致命): %s", exc)
            return

        for up in routable_providers():
            if up.id in self.providers:
                logger.warning(
                    "用户端点「%s」与一个已注册的提供商重名，已跳过 —— 不会顶掉它。" "请在面板上给这条端点改个名字。",
                    up.id,
                )
                continue
            models = up.models()
            cfg = ProviderConfig(
                name=up.id,
                api_key=api_key_for(up.id),
                base_url=up.base_url,
                models=models,
                default_model=models[0],
                env_key="",  # 密钥在 vault 里，没有对应的环境变量名
                source_type="user",
            )
            self.providers[up.id] = cfg
            if up.protocol == "anthropic":
                self.adapters[up.id] = AnthropicAdapter(cfg)
            elif up.protocol == "responses":
                self.adapters[up.id] = ResponsesAdapter(cfg)
            else:
                self.adapters[up.id] = OpenAIAdapter(cfg)

    def _discover_oneapi_models(self, base_url: str, api_key: str) -> List[str]:
        """从 config/api_config.json 读取已配置模型，并尝试通过 /v1/models 动态补充"""
        models: List[str] = []

        # 1. 读取 config/api_config.json 中预配置的模型
        try:
            config_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "api_config.json")
            with open(config_path, "r", encoding="utf-8") as f:
                api_cfg = json.load(f)
            configured = api_cfg.get("oneapi", {}).get("models", [])
            if isinstance(configured, list):
                models.extend(configured)
        except Exception as e:
            logger.debug(f"Could not load config/api_config.json for OneAPI models: {e}")

        # 2. 动态发现：调用 /v1/models
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(
                    f"{base_url}/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    remote_ids = [m["id"] for m in data.get("data", []) if isinstance(m, dict) and "id" in m]
                    for mid in remote_ids:
                        if mid not in models:
                            models.append(mid)
        except Exception as e:
            logger.debug(f"OneAPI /v1/models discovery failed (non-fatal): {e}")

        # 3. 若仍为空，使用保守默认值
        # 问不出来就如实返回空表。**不要在这里编型号** —— 从前这里会回
        # ``["gpt-4o", "gpt-4o-mini"]``,那是凭空造出两个这个网关未必认的串;
        # 调用方拿到非空列表,就没办法再区分"发现成功"与"发现失败"。
        # 空表的处理在调用方(不注册 + warning),见那里的说明。
        return models

    # ───────── 复杂度评估 ─────────

    def _compute_complexity_vector(
        self,
        messages: List[Dict],
        tools: Optional[List[Dict]] = None,
    ):
        """量化评估任务复杂度，返回 ComplexityVector (Pydantic model)

        5 维向量加权求和：
          - 上下文长度 (0.15)
          - 逻辑深度 (0.25)
          - 领域专业度 (0.20)
          - 精度要求 (0.20)
          - 工具需求 (0.20)
        """
        from core.schemas.routing import ComplexityVector

        # 拼接全部文本
        full_text = " ".join(m.get("content", "") for m in messages if isinstance(m.get("content"), str))
        text_lower = full_text.lower()
        char_count = len(full_text)

        # ── 维度 1: 上下文长度 (weight=0.15) ──
        # 粗略估算 token ≈ char_count / 3 (中文) 或 char_count / 4 (英文)
        estimated_tokens = char_count / 3.5
        dim_context = min(1.0, estimated_tokens / 8000)

        # ── 维度 2: 逻辑深度 (weight=0.25) ──
        logic_keywords = [
            "如果",
            "那么",
            "否则",
            "但是",
            "然而",
            "因为",
            "所以",
            "首先",
            "其次",
            "最后",
            "假设",
            "前提",
            "推导",
            "证明",
            "递归",
            "循环",
            "回溯",
            "遍历",
            "迭代",
            "条件",
            "判断",
            "分支",
            "嵌套",
            "复杂",
            "步骤",
            "流程",
            "逻辑",
            "if",
            "then",
            "else",
            "while",
            "for",
            "because",
            "therefore",
            "first",
            "second",
            "finally",
            "assume",
            "prove",
            "recursive",
            "algorithm",
            "iterate",
            "traverse",
            "backtrack",
        ]
        logic_hits = sum(1 for kw in logic_keywords if kw in text_lower)
        dim_logic = min(1.0, logic_hits / 6)

        # ── 维度 3: 领域专业度 (weight=0.20) ──
        domain_keywords = [
            # 代码 (含中文编程术语)
            "def ",
            "class ",
            "import ",
            "function",
            "async",
            "await",
            "return",
            "try:",
            "except",
            "raise",
            "lambda",
            "yield",
            "python",
            "java",
            "rust",
            "typescript",
            "javascript",
            "实现",
            "编程",
            "代码",
            "函数",
            "接口",
            "模块",
            "编译",
            "调试",
            "算法",
            "数据结构",
            "排序",
            "求解",
            "优化",
            "注解",
            "类型",
            "测试",
            "单元测试",
            "集成测试",
            # 数学
            "∑",
            "∫",
            "∂",
            "矩阵",
            "向量",
            "微分",
            "积分",
            "概率",
            "matrix",
            "vector",
            "derivative",
            "integral",
            "probability",
            # 专业
            "API",
            "SDK",
            "协议",
            "架构",
            "数据库",
            "索引",
            "并发",
            "事务",
            "database",
            "index",
            "concurrent",
            "transaction",
            "机器学习",
            "深度学习",
            "神经网络",
            "模型训练",
        ]
        domain_hits = sum(1 for kw in domain_keywords if kw in full_text.lower())
        dim_domain = min(1.0, domain_hits / 5)

        # ── 维度 4: 精度要求 (weight=0.20) ──
        precision_keywords = [
            "精确",
            "准确",
            "正确",
            "严格",
            "必须",
            "确保",
            "验证",
            "要求",
            "支持",
            "完整",
            "兼容",
            "标准",
            "规范",
            "exact",
            "precise",
            "correct",
            "strict",
            "must",
            "verify",
            "bug",
            "错误",
            "修复",
            "fix",
            "debug",
            "require",
        ]
        precision_hits = sum(1 for kw in precision_keywords if kw in text_lower)
        dim_precision = min(1.0, precision_hits / 4)

        # ── 维度 5: 工具需求 (weight=0.20) ──
        tool_keywords = [
            "文件",
            "目录",
            "搜索",
            "执行",
            "运行",
            "安装",
            "设备",
            "屏幕",
            "file",
            "directory",
            "search",
            "execute",
            "run",
            "install",
            "device",
            "screen",
            "打开",
            "关闭",
            "截图",
            "发送",
            "下载",
            "上传",
        ]
        tool_text_hits = sum(1 for kw in tool_keywords if kw in text_lower)
        has_tools = 1.0 if tools and len(tools) > 0 else 0.0
        dim_tools = min(1.0, max(tool_text_hits / 3, has_tools))

        # ── 返回结构化向量 ──
        return ComplexityVector(
            context_length=round(dim_context, 3),
            logic_depth=round(dim_logic, 3),
            domain_expertise=round(dim_domain, 3),
            precision_requirement=round(dim_precision, 3),
            tool_needs=round(dim_tools, 3),
        )

    def _compute_complexity_score(
        self,
        messages: List[Dict],
        tools: Optional[List[Dict]] = None,
    ) -> float:
        """兼容接口 — 返回加权分数 (float 0.0-1.0)"""
        return self._compute_complexity_vector(messages, tools).weighted_score

    # ───────── 路由决策 ─────────

    def classify_task(self, messages: List[Dict], hint: Optional[str] = None) -> TaskType:
        """根据消息内容分类任务类型"""
        if hint:
            try:
                return TaskType(hint)
            except ValueError:
                pass

        # 分析最后一条用户消息
        last_user_msg = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                # content 可能是 str,也可能是 OpenAI-vision 的分段 list
                # ([{type:text,...},{type:image_url,...}])——本 router 明确支持后者。
                # 直接 .lower() 会在 list 上 AttributeError,把整个 chat() 在路由前
                # 就打断(多模态 ambient 决策因此每次静默丢失画面输入)。先归一化。
                _content = m.get("content", "")
                if isinstance(_content, str):
                    last_user_msg = _content.lower()
                elif isinstance(_content, list):
                    last_user_msg = " ".join(
                        p.get("text", "") for p in _content if isinstance(p, dict) and p.get("type") == "text"
                    ).lower()
                break

        # 加权关键词 → 任务类型 (keyword, weight)
        weighted_patterns: Dict[TaskType, List[tuple]] = {
            TaskType.CODING: [
                ("代码", 2),
                ("编程", 2),
                ("函数", 2),
                ("类", 1),
                ("bug", 3),
                ("code", 3),
                ("implement", 3),
                ("debug", 3),
                ("function", 2),
                ("class", 1),
                ("api", 2),
                ("脚本", 2),
                ("script", 2),
            ],
            TaskType.REASONING: [
                ("为什么", 3),
                ("推理", 3),
                ("解释", 2),
                ("分析原因", 3),
                ("why", 3),
                ("reason", 3),
                ("explain", 2),
                ("思考", 2),
                ("逻辑", 3),
                ("论证", 2),
            ],
            TaskType.PLANNING: [
                ("计划", 3),
                ("规划", 3),
                ("步骤", 2),
                ("方案", 2),
                ("plan", 3),
                ("strategy", 3),
                ("分解", 2),
                ("目标", 1),
                ("路线图", 3),
                ("roadmap", 3),
            ],
            TaskType.CREATIVE: [
                ("创作", 3),
                ("写", 1),
                ("故事", 3),
                ("诗", 3),
                ("write", 1),
                ("create", 2),
                ("creative", 3),
                ("设计", 2),
                ("文章", 2),
                ("作文", 3),
            ],
            TaskType.ANALYSIS: [
                ("分析", 3),
                ("数据", 2),
                ("报告", 2),
                ("统计", 3),
                ("analyze", 3),
                ("data", 2),
                ("report", 2),
                ("评估", 2),
                ("比较", 2),
            ],
            TaskType.AGENT_CONTROL: [
                ("agent", 3),
                ("执行", 1),
                ("控制", 2),
                ("设备", 2),
                ("节点", 2),
                ("device", 3),
                ("node", 2),
                ("命令", 2),
                ("command", 2),
            ],
        }

        scores: Dict[TaskType, float] = {}
        for task_type, weighted_keywords in weighted_patterns.items():
            total_weight = sum(w for _, w in weighted_keywords)
            score = sum(w for kw, w in weighted_keywords if kw in last_user_msg)
            if score > 0:
                # Normalize by total possible weight
                scores[task_type] = score / max(total_weight, 1)

        if scores:
            return max(scores, key=scores.get)

        return TaskType.GENERAL

    def select_model_by_complexity(self, provider_name: str, task_type: TaskType, complexity: float) -> str:
        """根据复杂度选择模型 — 简单任务用轻量模型，复杂任务用强模型"""
        provider_models = PROVIDER_MODEL_MAP.get(provider_name, {})
        default = self.providers[provider_name].default_model

        # 本地单主脑(ollama/hf_local):用户启动时只选/只拉了一个模型
        # (OLLAMA_MODEL → default_model)。静态 per-task 映射假设装了 12b/e4b 全家桶,
        # 但本地通常只装了所选那一个 → 若按映射去调用未安装的 tag 会 404
        # (实测:选了 e2b,却按映射调 gemma4:12b → 404 全部失败)。
        # 故本地主脑一律用所选模型,不按复杂度在不存在的 tag 间换挡。
        if provider_name in ("ollama", "hf_local") and default:
            return default

        if complexity < 0.3:
            # LIGHT — 优先选快速/轻量模型
            return provider_models.get(TaskType.FAST_RESPONSE, default)
        elif complexity < 0.6:
            # MEDIUM — 用任务类型推荐的模型
            return provider_models.get(task_type, default)
        else:
            # HEAVY/EXPERT — 优先选推理/重型模型
            heavy_model = provider_models.get(TaskType.REASONING, default)
            return heavy_model

    def _can_see(self, provider: str, task_type: TaskType, complexity: float) -> bool:
        """这一轮如果选中这家,它会用的那个型号收不收图像。

        关键是**先算出型号再问**:问"这家能不能看图"会把纯代码档、检索问答档
        一起放进来,而它们正是同一家里看不见图的那几个。
        """
        from core.modality import IMAGE, can_receive

        cfg = self.providers.get(provider)
        if cfg is None:  # pragma: no cover - candidates 来自 self.providers
            return False
        model = self.select_model_by_complexity(provider, task_type, complexity)
        return can_receive(IMAGE, model, provider, cfg)

    def route(
        self,
        task_type: TaskType,
        preferred_provider: Optional[str] = None,
        complexity_score: float = 0.5,
        purpose: RoutingPurpose = RoutingPurpose.DIALOGUE,
    ) -> RoutingDecision:
        """
        根据任务类型 + 复杂度评分做出路由决策

        优先级：
        1. 用户指定的提供商
        2. 任务类型推荐的提供商（跳过不可用的）
        3. 任意可用提供商

        complexity_score: 0.0-1.0，影响模型等级选择
        purpose: 这次选脑为了什么（对话推理 / Agent 生成）。云端厂商按智能路由的打分排序，
            本地厂商仍排在最前；用途只调打分里的延迟与成本权重，见 ``RoutingPurpose``。

        LOCAL-BRAIN-FIRST: 当环境变量 USE_LOCAL_BRAIN_FIRST=true 时，
        优先检查本地 Ollama 是否可用，若可用则路由到本地主脑。
        """
        # ── 本地主脑优先检查 ───────────────────────────────────────────────
        # 若未强制指定提供商且启用了本地主脑优先策略
        if not preferred_provider and os.environ.get("USE_LOCAL_BRAIN_FIRST", "").lower() == "true":
            # 检查 Ollama 是否健康可用
            if "ollama" in self.providers:
                ollama_prov = self.providers["ollama"]
                if ollama_prov.is_available():
                    model = self.select_model_by_complexity("ollama", task_type, complexity_score)
                    return RoutingDecision(
                        provider="ollama",
                        model=model,
                        reason=f"本地主脑优先: Ollama 可用，任务类型 [{task_type.value}] 复杂度 {complexity_score:.2f}",
                        alternatives=[
                            f"{name}:{self.select_model_by_complexity(name, task_type, complexity_score)}"
                            for name in self._order_cloud_by_fit(
                                TASK_ROUTING_PREFERENCES.get(task_type, []), task_type, complexity_score, purpose
                            )
                            if name in self.providers and name != "ollama" and self.providers[name].is_available()
                        ],
                    )
            # 检查 HF 本地模型是否可用
            if "hf_local" in self.providers:
                hf_prov = self.providers["hf_local"]
                if hf_prov.is_available() and hf_prov.models:
                    model = self.select_model_by_complexity("hf_local", task_type, complexity_score)
                    if not model or model not in hf_prov.models:
                        model = hf_prov.default_model or hf_prov.models[0]
                    return RoutingDecision(
                        provider="hf_local",
                        model=model,
                        reason=f"本地主脑优先: HuggingFace 本地模型 [{model}] 可用，"
                        f"任务类型 [{task_type.value}] 复杂度 {complexity_score:.2f}",
                        alternatives=[
                            f"{name}:{self.select_model_by_complexity(name, task_type, complexity_score)}"
                            for name in self._order_cloud_by_fit(
                                TASK_ROUTING_PREFERENCES.get(task_type, []), task_type, complexity_score, purpose
                            )
                            if name in self.providers and name != "hf_local" and self.providers[name].is_available()
                        ],
                    )

        if preferred_provider and preferred_provider in self.providers:
            prov = self.providers[preferred_provider]
            if prov.is_available():
                model = self.select_model_by_complexity(preferred_provider, task_type, complexity_score)
                return RoutingDecision(
                    provider=preferred_provider,
                    model=model,
                    reason=f"用户指定提供商: {preferred_provider} (复杂度: {complexity_score:.2f})",
                )

        # 按任务偏好排序
        preferred_order = TASK_ROUTING_PREFERENCES.get(task_type, [])
        # 开源优先（默认开启）：开源提供商整体提到专有之前，保持原相对顺序；本地本就在最前。
        if os.environ.get("GALAXY_OPENSOURCE_FIRST", "true").lower() != "false":
            preferred_order = reorder_open_source_first(list(preferred_order))
        # L3 bandit:按历史表现(成功率/延迟/成本)重排候选;样本不足自动退回原序(冷启动零行为变化)。
        preferred_order = self._bandit_reorder(list(preferred_order), task_type)
        # 云端谁先谁后按智能路由打分（质量×复杂度、成本、延迟、实测），不照偏好表写死顺序；本地仍在最前。
        preferred_order = self._order_cloud_by_fit(preferred_order, task_type, complexity_score, purpose)
        alternatives = []

        for provider_name in preferred_order:
            if provider_name not in self.providers:
                continue
            prov = self.providers[provider_name]
            if not prov.is_available():
                continue

            model = self.select_model_by_complexity(provider_name, task_type, complexity_score)
            if not alternatives:
                selected = RoutingDecision(
                    provider=provider_name,
                    model=model,
                    reason=f"任务类型 [{task_type.value}] 复杂度 {complexity_score:.2f}",
                )
            alternatives.append(f"{provider_name}:{model}")

        # 偏好表没列、但已配好可用的(用户端点 / OneAPI 等)接在后面作失败转移,见 core/routing_tail.py
        tail = unlisted_available(self, preferred_order, task_type, complexity_score, purpose)
        pool = [f"{n}:{self.select_model_by_complexity(n, task_type, complexity_score)}" for n in tail]
        if alternatives:
            selected.alternatives = alternatives[1:] + pool  # 排除已选的第一个
            return selected

        # fallback: 列出来的都不可用 —— 没列的在前,有意不自动参与的(编码套餐)垫底
        pool += [f"{n}:{self.providers[n].default_model}" for n in last_resort(self, preferred_order)]
        if pool:
            first, _, model = pool[0].partition(":")
            return RoutingDecision(
                provider=first, model=model, reason=f"Fallback: 偏好表里没有可用的，改用 {first}", alternatives=pool[1:]
            )

        note_nothing_configured()  # 无可用提供商是一种状态,不是每次都报错(每 10 分钟提醒一次);返回指向 none 的降级决策
        return RoutingDecision(
            provider="none",
            model="none",
            reason="无可用提供商，请在 Dashboard 配置 API Key",
        )

    # ───────── 做任务：按实际情况选模型（fit-based） ─────────

    def _fit_scorer(
        self,
        candidates: List[str],
        task_type: TaskType,
        complexity_score: float,
        *,
        needs_timely: bool = False,
        prefer_local: bool = False,
        bandit: Tuple[Dict[str, Any], int],
        purpose: RoutingPurpose = RoutingPurpose.AGENT,
    ):
        """给一批候选 provider 造"按实际情况"的打分函数：质量 × 复杂度为主，成本、延迟、实测表现为辅。

        ``select_brain_for_task``（选一个）与 ``rank_cloud_providers``（云端排序）共用这一份，
        免得两处各写一套权重、日后只改了一处。``bandit`` 是 ``_bandit_stats`` 的结果，由调用方取，
        这样样本阈值的判定仍只有 ``_bandit_stats`` 那一处。
        """
        import os as _os

        # 权重（可经 env 微调）
        try:
            token_weight = float(_os.environ.get("GALAXY_ROUTE_TOKEN_WEIGHT", "0.6"))
        except ValueError:
            token_weight = 0.6
        try:
            latency_weight = float(_os.environ.get("GALAXY_ROUTE_LATENCY_WEIGHT", "0.5"))
        except ValueError:
            latency_weight = 0.5

        # 用途维度(RoutingPurpose)：同一个打分函数，只在这两处按用途调。
        #   对话 —— 人在等着看，延迟就是体感，无条件计入；
        #   Agent —— 要最强的组合，质量第一：成本降权，延迟仍只在调用方明说需要及时时才计。
        if purpose is RoutingPurpose.DIALOGUE:
            needs_timely = True
        elif purpose is RoutingPurpose.AGENT:
            token_weight *= 0.5

        task_pref = TASK_ROUTING_PREFERENCES.get(task_type, [])
        # 成本/延迟归一化基准（避免量纲压过质量）
        max_cost = max((self.providers[n].cost_per_1k_output for n in candidates), default=0.0) or 1.0
        max_lat = max((self.providers[n].latency_avg_ms for n in candidates), default=0.0) or 1.0

        # 实测表现(L3 bandit 的历史统计)。此前这条打分【完全没接】bandit——它只吃
        # 手工维护的 PROVIDER_QUALITY_TIER,而 bandit 全仓只在 route() 里被调用一处。
        # 于是 agent 团队选脑(agent_team → select_brain_for_role → 本函数)走的这条路,
        # 拿不到任何真实成功率/延迟/成本反馈,全凭手写档位。所有者原话:「这玩意不应该
        # 交给智能路由自己选吗」——接上之后,手写档位退化为【冷启动先验】,有实测数据时
        # 由实测修正它。
        _bstats, _btotal = bandit
        try:
            observed_weight = float(_os.environ.get("GALAXY_ROUTE_OBSERVED_WEIGHT", "1.0"))
        except ValueError:
            observed_weight = 1.0

        def _score(name: str) -> float:
            cfg = self.providers[name]
            quality = _provider_quality_tier(name, cfg)  # 1..3(冷启动先验)
            # 任务相关度：在该任务偏好表里 = 更贴合
            task_fit = 1.0 if name in task_pref else 0.6
            # 主：质量 × (0.5+复杂度) —— 越难越看重质量
            score = quality * (0.5 + complexity_score) * task_fit
            # 次：适度 token（同档次便宜优先）
            score -= token_weight * (cfg.cost_per_1k_output / max_cost)
            # 条件：仅任务需要及时响应时计入延迟
            if needs_timely:
                score -= latency_weight * (cfg.latency_avg_ms / max_lat)
            # 实测修正:_bandit_score 的利用项是"成功率 − 延迟/成本/啰嗦惩罚",落在
            # [0,1]；以 0.5 为中线,好于中线加分、差于中线减分。
            # 没试过的 provider(+inf)【不参与】——这里与 route() 里的乐观初始化刻意不同:
            # route() 只有顺序这一个信号,把没试过的排前面才有机会被探索;而本函数已有
            # 静态档位当先验,再让 +inf 压过一切,等于让"从未试过"直接抢走一整个 agent
            # 的活,一次坏选择的代价远高于少探索一次。
            if _btotal:  # 0 = 样本不足(_bandit_stats 已判);此时完全按静态先验走
                b = self._bandit_score(name, _bstats, _btotal)
                if b != float("inf"):
                    score += observed_weight * (min(1.0, b) - 0.5)
            # 平局打破：开源/本地 + 显式本地偏好
            #
            # 按【模型】判开源,不按 provider 猜(见 core/model_openness.py)。原先这里
            # 是 `name in OPEN_SOURCE_PROVIDERS`,与 reorder_open_source_first() 对
            # "未登记"的处理正好相反(那边注释明写未知按开源处理、这边不给加分),同一个
            # provider 排序时算开源、打分时算非开源。改走同一个判定入口消除该矛盾;
            # 顺带修正 moonshot 这种一家兼有两种权重状态的:kimi-k2.* 是开放权重,
            # moonshot-v1-* 是闭源,而整家被登记成开源,后者一直在白拿这份加分。
            if _treat_as_open_source(
                name,
                self.select_model_by_complexity(name, task_type, complexity_score),
                open_source_providers=frozenset(OPEN_SOURCE_PROVIDERS),
                proprietary_providers=frozenset(PROPRIETARY_PROVIDERS),
            ):
                score += 0.15
            if prefer_local and name in ("ollama", "hf_local"):
                score += 0.5
            return score

        return _score

    def _brain_candidates(
        self,
        task_type: TaskType,
        complexity_score: float,
        *,
        has_multimodal: bool = False,
        only_providers: Optional[List[str]] = None,
    ) -> List[str]:
        """选脑的候选面：已填 key + 健康 + 有 adapter，再按调用方收窄、按模态过滤。

        ``select_brain_for_task``（选一个）与 ``rank_brains_for_task``（排名）共用，
        两处不各写一份过滤。
        """
        # ── 候选 = 已填 key + 健康 + 有 adapter（没填的天然不在 providers）──
        candidates = [
            name for name, cfg in self.providers.items() if cfg.is_available() and self.adapters.get(name) is not None
        ]
        # 把候选面收窄到调用方指定的那一批（把关角色用它只在云端里选）。
        # 收窄到空时**不**悄悄放开 —— 交回 provider="none"，由调用方决定怎么回落；
        # 在这里自作主张放开，等于把"只在云端选"变成一句没有效力的话。
        if only_providers is not None:
            allow = set(only_providers)
            candidates = [n for n in candidates if n in allow]
        # 不要本地模型的机器(core/local_brain_policy.py):有云端可用就不把 CPU 上的本地型号当候选
        if not self._local_first():
            candidates = [n for n in candidates if not is_local_provider(n, self.providers[n])] or candidates
        # ── 模态硬过滤:按**这一轮会选中的那个型号**判,不按厂商判 ──
        #
        # 以前这里读的是 provider 级的 multimodal 旗标。"这家有能看图的型号"
        # 不等于"这一轮选中的型号能看图":同一家里 gpt-5.3-codex 是纯代码档、
        # sonar 系是检索问答,选中它们再把图发过去,上游多半**不报错**,忽略图像
        # 照常作答 —— 于是没有任何人会发现模型其实没看见那张图。
        if has_multimodal:
            mm = [n for n in candidates if self._can_see(n, task_type, complexity_score)]
            if mm:
                candidates = mm
            else:
                logger.warning(
                    "这一轮带着图像,但已配置的提供商里没有一个会选中能看图的型号 —— "
                    "图会在发出前被压成文字。判据见 core.modality.input_modalities。"
                )
        return candidates

    def _local_first(self) -> bool:
        """本地厂商排在云端前面吗。判据只在 core/local_brain_policy.py。"""
        from core.local_brain_policy import local_brain_wanted

        has_cloud = any(not is_local_provider(n, c) for n, c in self.providers.items())
        return local_brain_wanted(has_cloud=has_cloud)[0]

    def cloud_provider_names(self) -> List[str]:
        """当前可用的云端厂商（非本地、已填 key、健康、有 adapter）。"""
        return [
            name
            for name, cfg in self.providers.items()
            if not is_local_provider(name, cfg) and cfg.is_available() and self.adapters.get(name) is not None
        ]

    def rank_brains_for_task(
        self,
        task_type: TaskType,
        complexity_score: float = 0.5,
        *,
        purpose: RoutingPurpose = RoutingPurpose.AGENT,
        has_multimodal: bool = False,
        needs_timely: bool = False,
        only_providers: Optional[List[str]] = None,
        limit: int = 3,
    ) -> List[RoutingDecision]:
        """按同一套打分给候选**排名**，返回前 ``limit`` 个决策（最优在前）。

        给要"最优组合 + 失败换备选"的调用方用（特种部队）。云端厂商的型号按
        ``select_model_by_complexity`` 解析；本地厂商不走这里（本地型号要按槽位解析，
        见 ``select_brain_for_task``）。无候选返回空列表。
        """
        candidates = self._brain_candidates(
            task_type, complexity_score, has_multimodal=has_multimodal, only_providers=only_providers
        )
        candidates = [n for n in candidates if not is_local_provider(n, self.providers.get(n))]
        if not candidates:
            return []
        score = self._fit_scorer(
            candidates,
            task_type,
            complexity_score,
            needs_timely=needs_timely,
            bandit=self._bandit_stats(task_type),
            purpose=purpose,
        )
        ranked = sorted(candidates, key=score, reverse=True)[: max(1, limit)]
        return [
            RoutingDecision(
                provider=name,
                model=self.select_model_by_complexity(name, task_type, complexity_score),
                reason=(
                    f"fit 排名第{i + 1}: {name} purpose={purpose.value} task={task_type.value} "
                    f"complexity={complexity_score:.2f} score={score(name):.2f}"
                ),
            )
            for i, name in enumerate(ranked)
        ]

    def _order_cloud_by_fit(
        self, order: List[str], task_type: TaskType, complexity_score: float, purpose: RoutingPurpose
    ) -> List[str]:
        """把偏好表里的**云端**厂商按打分重排；本地厂商原位不动、仍排在最前。

        偏好表只决定"谁有资格进候选"，云端谁先谁后由智能路由按实际情况与模型性能定。
        本地优先是既有语义，不碰。

        这是对话热路径上的"锦上添花"：排序本身出任何问题都**退回偏好表原序**，绝不能把路由弄坏。
        """
        try:
            avail = [n for n in order if n in self.providers and self.providers[n].is_available()]
            local = [n for n in avail if is_local_provider(n, self.providers[n])]
            cloud = [n for n in avail if n not in local]
            if local and cloud and not self._local_first():
                rest = [n for n in order if n not in local and n not in cloud]
                return self._order_cloud_by_fit(cloud, task_type, complexity_score, purpose) + local + rest
            if len(cloud) < 2:
                return order
            score = self._fit_scorer(
                cloud, task_type, complexity_score, bandit=self._bandit_stats(task_type), purpose=purpose
            )
            ranked = sorted(cloud, key=score, reverse=True)
            rest = [n for n in order if n not in local and n not in ranked]
            return local + ranked + rest
        except Exception as exc:  # noqa: BLE001
            logger.debug("云端排序失败，按偏好表原序: %s", exc)
            return order

    def select_brain_for_task(
        self,
        task_type: TaskType,
        complexity_score: float = 0.5,
        *,
        has_multimodal: bool = False,
        needs_timely: bool = False,
        prefer_local: bool = False,
        only_providers: Optional[List[str]] = None,
        purpose: RoutingPurpose = RoutingPurpose.AGENT,
    ) -> RoutingDecision:
        """做任务时的"按实际情况"选模型（区别于交流基座的开源/本地优先）。

        用户规则（优先级）：
          1. 主    — 完成质量/能力最强优先（quality tier × 复杂度）
          2. 次    — 适度看 token 成本（同档次内便宜优先）
          3. 条件  — 仅当任务需要及时响应(needs_timely)才把延迟纳入
        硬约束：
          - 只在【已填 key 且健康】的提供商里选（没填的不在 self.providers）
          - 有多模态输入 → 只在多模态可用的提供商里选
          - 同档次平局：开源/本地优先（平局打破，而非无脑前移）

        ``purpose`` 是打分里并列的一个评定维度（见 :class:`RoutingPurpose`）：默认 ``AGENT``
        （Agent 生成 / 协作，质量第一、成本降权）；对话推理走 :meth:`route`，那边默认 ``DIALOGUE``。

        Returns:
            RoutingDecision(provider, model, reason)；无候选时 provider="none"。
        """
        candidates = self._brain_candidates(
            task_type, complexity_score, has_multimodal=has_multimodal, only_providers=only_providers
        )
        if not candidates:
            return RoutingDecision(provider="none", model="none", reason="无已配置可用提供商")

        # 实测表现(L3 bandit)；样本不足时 _bandit_stats 返回 total=0，打分完全按静态先验走
        _bstats, _btotal = self._bandit_stats(task_type)
        _score = self._fit_scorer(
            candidates,
            task_type,
            complexity_score,
            needs_timely=needs_timely,
            prefer_local=prefer_local,
            bandit=(_bstats, _btotal),
            purpose=purpose,
        )

        best = max(candidates, key=_score)
        model = self.select_model_by_complexity(best, task_type, complexity_score)
        # 选中的是本地 provider 时，型号要按**推理位**解析，而不是拿它的 default_model。
        #
        # ``select_model_by_complexity`` 对本地 provider 一律早退回 default_model
        # （刻意的：本地通常只装了所选那一个 tag，按复杂度换挡会 404 到没装的 tag）。
        # 但双模型档下"那一个 tag"是感知位 —— 于是走这条路的角色会被派给那个负责
        # 看/听的模型，而真正该干文本活的推理位一次都轮不到。
        #
        # 这正是 tests/test_local_routing_resolves_by_slot.py 当初要修的缺陷。
        # 那次只修了硬优先本地那一条分支；产出角色改成按能力选之后，它们走的是
        # **这一条**，同一个洞在这里重新出现。两条路都得按槽位解析才算修干净。
        if is_local_provider(best, self.providers.get(best)):
            slotted = self._local_by_slot(SLOT_REASONING, role="fit", task=task_type)
            if slotted is not None:
                # **整个决策**换成槽位那一份，不只是换型号：两个槽位可能落在不同的
                # 本地 provider 上（感知位在 ollama、推理位在那台 OpenAI 兼容服务），
                # 只改型号会得到 "provider=ollama, model=推理位型号" 这种发不出去的组合。
                return RoutingDecision(
                    provider=slotted.provider,
                    model=slotted.model,
                    reason=f"fit-based 选中本地 → 按推理位解析: {slotted.provider}:{slotted.model}",
                )
        if best == "hf_local" and (not model or model not in self.providers[best].models):
            model = self.providers[best].default_model or (
                self.providers[best].models[0] if self.providers[best].models else model
            )
        return RoutingDecision(
            provider=best,
            model=model,
            reason=(
                f"fit-based: {best}:{model} quality={_provider_quality_tier(best)} "
                f"task={task_type.value} complexity={complexity_score:.2f} "
                f"mm={has_multimodal} timely={needs_timely}"
            ),
        )

    # ───────── 本地槽位解析（一个模型还是两个，上层写法一样） ─────────

    def _provider_serving(self, tag: str) -> Optional[Tuple[str, str]]:
        """哪个**本地** provider 托管着这个目录 tag,以及**该向它报哪个模型 id**。

        返回 ``(provider_name, model_id)``;没人托管返回 None。

        两个 id 常常不是一回事:目录里叫 ``openbmb/minicpm-o4.5``,而 OpenVINO
        Model Server 或 llama.cpp server 会按自己那套命名报(如
        ``MiniCPM-o-4_5-int4-ov``)。按目录 tag 去调它只会 404。所以匹配三级:

        1. 名字对得上(精确 / Ollama 的根名松匹配,与 ``_discover_providers`` 里
           主脑归并同一套口径);
        2. 用户**显式声明**了这台服务伺候的是哪个目录型号
           (``GALAXY_LOCAL_OPENAI_SERVES``)—— 只有起服务的人知道自己装的是什么,
           这里不猜;
        3. 都不满足 → None,交回原路径。

        按 ``source_type`` 找,不写死 provider 名单 —— Intel 侧那台 OpenAI 兼容
        服务(``local_openai``)是配出来的,写死名单它就永远进不来。

        第 2 条的声明也是**按泳道各有一个**(``{前缀}_SERVES``):两台服务伺候的是
        不同的位,共用一个声明就等于说"这两台装的是同一个型号"。此前这里写死了
        ``name == "local_openai"``——就在上面那句"不写死名单"的下一行,而当时只有
        一条泳道,写死与不写死没有可观测差别。
        """
        root = tag.split(":")[0]
        declared_by_provider = {
            lane["provider"]: os.environ.get(f"{lane['env_prefix']}_SERVES", "").strip() for lane in _LOCAL_OPENAI_LANES
        }
        for name, cfg in self.providers.items():
            if cfg.source_type not in ("local", "hf_local"):
                continue
            if self.adapters.get(name) is None or not cfg.is_available():
                continue
            if tag == cfg.default_model or tag in cfg.models:
                return (name, tag)
            matched = next((m for m in cfg.models if m == tag or m.split(":")[0] == root), None)
            if matched:
                return (name, matched)
            declared = declared_by_provider.get(name, "")
            if declared and declared == tag and cfg.default_model:
                # 声明过:目录 tag 归本档,实际调用报服务自己那套 id。
                return (name, cfg.default_model)
        return None

    def _local_by_slot(self, slot_role: str, *, role: str, task: TaskType) -> Optional[RoutingDecision]:
        """按主脑名册的**槽位**取本地模型;取不到返回 None 交回原路径。

        为什么非要有这一步:原来本地这一支是 ``for local in ("ollama","hf_local")``
        取第一个可用的 provider,再由 ``select_model_by_complexity`` 对本地**一律
        早退回 default_model**。也就是说本地侧根本没有"哪个模型"这个概念 ——
        配了两个本地模型(感知位 + 推理位)时,两个角色会解析到同一个 default_model,
        ``ROLE_BRAIN_HINTS`` 里的角色区分在本地这边落不了地。

        云端那半边一个字不动:重角色(critic/reviewer/reasoner/coordinator/planner/
        analyst)是 ``prefer_local: False`` 的**常驻归属**,压根走不到这里。
        """
        try:
            from core.model_catalog import model_for_role  # noqa: PLC0415

            tag = model_for_role(slot_role)
        except Exception as exc:  # noqa: BLE001
            logger.debug("槽位解析不可用(回落原本地路径): %s", exc)
            return None
        if not tag:
            return None
        hosted = self._provider_serving(tag)
        if hosted is None:
            # 槽位指定的模型没有任何本地 provider 托管 —— 多半是那一位还没装/没起。
            # 这里**不**静默改派给另一个本地模型:那正是"选了两个模型却全落到一个
            # 上"的形状。交回原路径,由它按可用性决定。
            #
            # 但"交回原路径"本身必须**响亮**。真实路径实测:C 档下推理位没起时,
            # 这里返回 None,下游按可用性 fit-based 又把活派给了感知位 —— 结果和
            # 静默改派一模一样,而唯一的痕迹是一行 debug。用户看到的是"两个模型
            # 都配好了、系统也在跑",实际那一位从没上过岗。
            #
            # 一个本地 provider 都没注册 = 这就是**纯云端方案**,不是漏配。
            # 实测:纯云端安装(档位还是默认的 A)每次派活都会喊一句"本地槽位没上岗",
            # 而路由结果完全正确 —— 那是误报,而且会把真正的漏配淹掉。
            if not any(is_local_provider(n, c) for n, c in self.providers.items()):
                logger.debug("本地一个 provider 都没有(纯云端方案),槽位解析跳过")
                return None

            # 每个 (槽位, tag) 只喊一次:这条路径每次路由都会走到,喊满屏等于没喊。
            warned = getattr(self, "_warned_unhosted_slots", None)
            if warned is None:
                warned = set()
                self._warned_unhosted_slots = warned
            if (slot_role, tag) not in warned:
                warned.add((slot_role, tag))
                logger.warning(
                    "本地[%s]槽位配的是 %s,但没有任何本地 provider 托管它 —— 这一位没上岗。"
                    "本次按可用性回落(很可能落到另一个本地模型上,失去两位分工的意义)。"
                    "检查:该模型是否已装/服务是否已起;若服务按自己那套命名报模型 id,"
                    "用 GALAXY_LOCAL_OPENAI_SERVES(核显那台)或 GALAXY_REASONING_OPENAI_SERVES"
                    "(独显那台)声明它伺候的是哪个目录型号 —— 两条泳道各有各的。",
                    slot_role,
                    tag,
                )
            return None
        provider, model_id = hosted
        return RoutingDecision(
            provider=provider,
            model=model_id,
            reason=f"角色[{role}] 轻角色→本地[{slot_role}]槽位: {provider}:{model_id} task={task.value}",
        )

    # ───────── 角色 → 脑 绑定（大小模型配合） ─────────

    def select_brain_for_role(
        self,
        role: str,
        complexity_score: float = 0.5,
        task_type: Optional[TaskType] = None,
    ) -> RoutingDecision:
        """为一个协作角色选择脑，并把结论**记成只读回执**。

        本方法是 :meth:`_select_brain_for_role_impl` 的唯一入口，除了记账不改变
        任何行为。拆成两层而不是在实现里逐个 return 前面加一行，是因为实现里有
        五个返回点（槽位命中／本地直选／云端把关／通用质量优先／退回 route()），
        逐点记账等于把"这一轮谁在想"这件事复制五份 —— 以后加一条分支必然漏记，
        而漏记的表现是渲染端画着上一轮的 locus，看上去完全正常。

        回执的用处见 :mod:`core.thinking_locus`：渲染契约的 ``thinking_locus``
        与模态协商的第四维 ``negotiate(locus=...)`` 都读它。
        """
        hint = ROLE_BRAIN_HINTS.get(role, {"prefer_local": True, "task_type": TaskType.GENERAL, "min_complexity": 0.0})
        decision = self._select_brain_for_role_impl(role, complexity_score, task_type)
        try:
            self._record_thinking_locus(role, hint, decision)
        except Exception as exc:  # noqa: BLE001 — 记账绝不该影响路由本身
            logger.debug("路由回执记录失败 role=%s: %s", role, exc)
        return decision

    def _record_thinking_locus(self, role: str, hint: Dict[str, Any], decision: RoutingDecision) -> None:
        """把角色意图与实际落点的关系当场算出来，记进回执。

        ``route_type`` 与 ``is_fallback`` 在这里算而不是在回执模块里算：只有这里
        同时握着**角色意图**（hint）和**实际落点**（decision）。回执模块拿到的只有
        结论，要还原意图就只能去解析 reason 那句中文，改一次措辞就会静默失效。
        """
        from core.thinking_locus import record  # noqa: PLC0415

        prefer_local = bool(hint.get("prefer_local", False))
        prefer_remote = bool(hint.get("prefer_remote", False))
        if prefer_local:
            route_type = "dispatch"
        elif prefer_remote:
            route_type = "gatekeep"
        else:
            route_type = "produce"

        cfg = self.providers.get(decision.provider)
        local = is_local_provider(decision.provider, cfg) if cfg is not None else False
        # 产出角色没有位置偏好（"按能力选，不按位置选"），所以它落在哪边都不是回落。
        is_fallback = (prefer_local and not local) or (prefer_remote and local)
        record(
            provider=decision.provider,
            model=decision.model,
            role=role,
            is_local=local,
            route_type=route_type,
            reason=decision.reason,
            is_fallback=is_fallback,
        )

    def _select_brain_for_role_impl(
        self,
        role: str,
        complexity_score: float = 0.5,
        task_type: Optional[TaskType] = None,
    ) -> RoutingDecision:
        """为一个协作角色选择"最便宜够用"的脑（provider + model）。

        实现"大小模型配合"的执行层：
          - 轻角色(executor/worker/researcher...) → 本地小模型优先；
          - 重角色(critic/reviewer/reasoner/coordinator...) → 开源大模型 API 优先。

        Args:
            role: 角色名（见 ROLE_BRAIN_HINTS），未知角色按 GENERAL/本地优先处理。
            complexity_score: 任务复杂度，影响同一 provider 内的模型大小选择。
            task_type: 显式任务类型；为 None 时用角色提示里的默认 task_type。

        Returns:
            RoutingDecision(provider, model, reason)；无可用提供商时 provider="none"。
        """
        hint = ROLE_BRAIN_HINTS.get(role, {"prefer_local": True, "task_type": TaskType.GENERAL, "min_complexity": 0.0})
        eff_task = task_type or hint["task_type"]
        # 重角色用 max(任务复杂度, 角色最低复杂度) 确保选到足够强的模型
        eff_complexity = max(complexity_score, hint.get("min_complexity", 0.0))

        # 大小模型配合：
        #   - 轻角色(executor/worker...) → 本地小模型【硬】优先（这是设计意图：本地做，
        #     云端审；不让云端强模型抢走 executor），无本地时才 fit-based。
        #   - 重角色(critic/reviewer...) → fit-based 质量优先。
        def _avail(name: str) -> bool:
            return (
                name in self.providers and self.providers[name].is_available() and self.adapters.get(name) is not None
            )

        if hint["prefer_local"]:
            # 先按**槽位**要人:agent 角色干的是文本/工具的活 → 推理位。
            # 单模型档时推理位就是那个唯一的模型,解析结果与下面的旧路径一致。
            slotted = self._local_by_slot(SLOT_REASONING, role=role, task=eff_task)
            if slotted is not None:
                return slotted
            for local in ("ollama", "hf_local"):
                if _avail(local):
                    model = self.select_model_by_complexity(local, eff_task, eff_complexity)
                    if local == "hf_local" and (not model or model not in self.providers[local].models):
                        model = self.providers[local].default_model or (
                            self.providers[local].models[0] if self.providers[local].models else model
                        )
                    return RoutingDecision(
                        provider=local,
                        model=model,
                        reason=f"角色[{role}] 轻角色(本地小模型优先): {local}:{model} task={eff_task.value}",
                    )

        # 把关角色：先在**云端**里按质量选 —— 换一个脑子看，才是审核的意义。
        # 一个云端 provider 都没有时自然落空，继续往下走通用质量优先(纯本地方案照跑)。
        if hint.get("prefer_remote", False):
            remote_only = [n for n, c in self.providers.items() if not is_local_provider(n, c)]
            if remote_only:
                decision = self.select_brain_for_task(
                    eff_task, complexity_score=eff_complexity, only_providers=remote_only
                )
                if decision.provider != "none":
                    decision.reason = f"角色[{role}] 把关角色(常驻云端) → {decision.reason}"
                    return decision

        decision = self.select_brain_for_task(eff_task, complexity_score=eff_complexity)
        if decision.provider != "none":
            if hint["prefer_local"]:
                role_kind = "派活角色(无本地→fit)"
            elif hint.get("prefer_remote", False):
                role_kind = "把关角色(无云端→回落本地)"
            else:
                role_kind = "产出角色(按能力选)"
            decision.reason = f"角色[{role}] {role_kind} → {decision.reason}"
            return decision

        # 无候选 → 退回通用 route()（这是给 Agent 角色选脑，用途按 Agent 算）
        return self.route(eff_task, complexity_score=eff_complexity, purpose=RoutingPurpose.AGENT)

    # ───────── 本地主脑优先路由 ─────────

    def route_multimodal_first(
        self,
        active_modalities: Optional[List[str]] = None,
        task_type: TaskType = TaskType.GENERAL,
        complexity_score: float = 0.5,
    ) -> RoutingDecision:
        """Native-multimodal-first routing policy (PR-20).

        Implements a three-tier routing hierarchy for requests that carry
        multimodal perception input:

        1. **Native multimodal** — provider with ``multimodal=True`` and
           ``status != DOWN``.  Returns immediately on first match.
        2. **Partial / text-capable** — any available provider even if it
           lacks native multimodal support.  Uses ``task_type`` routing.
           The caller is responsible for feeding derived ``fusion_summary``
           text as the model input (see :attr:`OpenClawd._fusion_suffix`).
        3. **Advisory / no-op** — returned when no provider is reachable at all.

        The ``RoutingDecision.reason`` field encodes the tier selected and
        which modalities drove the choice, making the decision auditable via
        the :class:`~core.schemas.unified_control_plan.UnifiedControlPlan`.

        Parameters
        ----------
        active_modalities:
            List of modality strings present in the current perception state
            (e.g. ``["image", "audio"]``).  ``None`` or empty list indicates
            a text-only request.
        task_type:
            Task type hint for tie-breaking among multimodal providers.
        complexity_score:
            Complexity score ``[0.0, 1.0]`` used by model-tier selection.

        Returns
        -------
        RoutingDecision
            Always returns a decision; ``provider="none"`` signals advisory/no-op.
        """
        modalities = active_modalities or []

        # ── Tier 1: native multimodal-capable providers ──────────────────────
        mm_candidates: List[RoutingDecision] = []
        for name, prov in self.providers.items():
            if not prov.is_available():
                continue
            if not prov.multimodal:
                continue
            model = self.select_model_by_complexity(name, task_type, complexity_score)
            modality_str = "+".join(modalities) if modalities else "generic"
            mm_candidates.append(
                RoutingDecision(
                    provider=name,
                    model=model,
                    reason=(
                        f"native_multimodal_first: tier=1 provider={name} "
                        f"modalities=[{modality_str}] complexity={complexity_score:.2f}"
                    ),
                    alternatives=[],
                )
            )

        if mm_candidates:
            # Prefer providers that appear early in the task routing preference order.
            preferred_order = TASK_ROUTING_PREFERENCES.get(task_type, [])
            preferred_index: Dict[str, int] = {name: idx for idx, name in enumerate(preferred_order)}
            ordered = sorted(
                mm_candidates,
                key=lambda d: preferred_index.get(d.provider, len(preferred_order)),
            )
            best = ordered[0]
            best.alternatives = [f"{d.provider}:{d.model}" for d in ordered[1:]]
            return best

        # ── Tier 2: no native multimodal provider available ──────────────────
        # Route to any available provider using standard task routing.
        # The caller is responsible for using fusion_summary as the model input.
        tier2 = self.route(task_type=task_type, complexity_score=complexity_score)
        if tier2.provider != "none":
            modality_str = "+".join(modalities) if modalities else "none"
            tier2.reason = (
                f"native_multimodal_first: tier=2 native_unavailable "
                f"modalities=[{modality_str}] fallback_provider={tier2.provider} "
                f"degraded_to=text_capable"
            )
            return tier2

        # ── Tier 3: advisory / no-op ──────────────────────────────────────────
        return RoutingDecision(
            provider="none",
            model="none",
            reason=("native_multimodal_first: tier=3 advisory " "no_providers_available degraded_to=no_op"),
        )

    # route_with_cost_policy() 已删除(约 110 行)。
    #
    # 依据:① 全仓零外部引用(无测试/文档/治理哨兵提及);② 它的成本策略已被
    # UnifiedLLMRouter + config/llm_routing_policy.yaml 真实承担 —— 那边按任务类型
    # 配 cost_budget.max_cost_per_1k_tokens,_check_cost_budget() 在
    # core/unified/llm_router.py:788 被真实调用,经 openclawd.py:1263 进入;
    # ③ 它的打分是 select_brain_for_task() 的较弱重复(没有质量档、没有实测表现、
    # 没有按模型判开闭源)。把它接上等于造出第二套互相竞争的成本策略 —— 正是本轮
    # 合并 7 份重复助手要消除的那类漂移。
    # 它独有的 llm_hint 护栏(LLM 建议只能在规则选定候选集内生效)在统一层已有等价
    # 实现(llm_router.py:257-261 只在已知优先级内重排)。
    # ───────── Identity injection helper ─────────

    def _inject_identity_to_messages(self, messages: List[Dict]) -> List[Dict]:
        """Inject Agent identity into system prompt.

        PR-STABILITY-IDENTITY: Prepends the Agent's self-description
        to the system message so the model knows who it is.
        """
        try:
            from core.agent_identity_memory import get_identity_memory  # noqa: PLC0415

            identity = get_identity_memory()
            identity_text = identity.get_system_prompt_addition()
            has_system = False
            for msg in messages:
                if msg.get("role") == "system":
                    existing = msg.get("content", "")
                    if identity_text not in existing:
                        msg["content"] = existing + "\n\n" + identity_text
                    has_system = True
                    break
            if not has_system and identity_text:
                messages = [{"role": "system", "content": identity_text}] + list(messages)
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        return messages

    # ─────────────────── L2 级联路由(FrugalGPT) ───────────────────
    @staticmethod
    def _default_answer_adequate(response: "LLMResponse", min_chars: int = 1) -> bool:
        """默认质量判据:答案非空、达到最小长度、不是明显的失败/拒答。级联路由用它
        判断"便宜模型这次答得够不够好、要不要升级到更贵的下一档"。"""
        try:
            text = (response.content or "").strip()
        except Exception:  # noqa: BLE001
            return False
        if len(text) < max(1, min_chars):
            return False
        low = text.lower()
        bad_markers = (
            "i cannot",
            "i can't help",
            "as an ai language model",
            "i'm unable to",
            "无法回答",
            "抱歉，我不能",
            "对不起，我无法",
            "error:",
            "internal server error",
            "rate limit",
        )
        if any(m in low for m in bad_markers):
            return False
        return True

    @staticmethod
    def _capability_floor_for_complexity(complexity: float) -> int:
        """把任务复杂度(0..1)映射到【最低能力档】。要点:难任务直接从强档起步,不在注定
        答不好的便宜档上白白试错一轮——这正是"按任务实际情况来"而非一律盲目从最便宜档试。
          complexity ≥ 0.70 → 档 3(前沿/强开源)
          complexity ≥ 0.35 → 档 2(强)
          否则              → 档 1(本地轻量也够)
        可用 GALAXY_CASCADE_FLOOR_HI / _MID 覆写阈值。"""
        try:
            hi = float(os.environ.get("GALAXY_CASCADE_FLOOR_HI", "0.70") or "0.70")
            mid = float(os.environ.get("GALAXY_CASCADE_FLOOR_MID", "0.35") or "0.35")
        except ValueError:
            hi, mid = 0.70, 0.35
        if complexity >= hi:
            return 3
        if complexity >= mid:
            return 2
        return 1

    def _cost_ordered_ladder(
        self, task_type: TaskType, max_stages: int = 3, require_multimodal: bool = False, min_tier: int = 1
    ) -> List[Tuple[str, str]]:
        """构造【便宜→贵】的候选梯队 [(provider, model), ...]:先按能力档下限 min_tier 过滤
        (任务难就不带本地轻量档,避免注定失败的一轮),再在合格集合里按 cost_per_1k_output
        升序(便宜的强开源如 deepseek 天然靠前 → 既够强又省钱),require_multimodal 时只保留
        多模态提供商,每档用它对该任务的推荐模型(无则 default),最多 max_stages 档。

        兜底:若没有任何提供商达到 min_tier(例如只配了本地模型),降级忽略下限用全量可用集合
        ——宁可用弱档兜底,也不空手而归。"""

        def _pool(floor: int) -> List["ProviderConfig"]:
            return [
                cfg
                for name, cfg in self.providers.items()
                if name in self.adapters
                and cfg.is_available()
                and (not require_multimodal or cfg.multimodal)
                and _provider_quality_tier(name, cfg) >= floor
            ]

        avail = _pool(min_tier)
        if not avail and min_tier > 1:
            avail = _pool(1)  # 达不到能力下限 → 降级兜底,不返回空
            if avail:
                logger.info("级联路由:无提供商达能力档 %d,降级用全量可用集合兜底", min_tier)
        avail.sort(key=lambda c: (c.cost_per_1k_output, c.cost_per_1k_input))
        ladder: List[Tuple[str, str]] = []
        for cfg in avail[: max(1, max_stages)]:
            model = PROVIDER_MODEL_MAP.get(cfg.name, {}).get(task_type) or cfg.default_model
            ladder.append((cfg.name, model))
        return ladder

    async def chat_cascade(
        self,
        messages: List[Dict],
        task_type: TaskType = TaskType.GENERAL,
        *,
        judge: Optional[Callable[["LLMResponse"], bool]] = None,
        max_stages: int = 3,
        min_chars: int = 1,
        complexity: Optional[float] = None,
        require_multimodal: bool = False,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        tools: Optional[List[Dict]] = None,
        **kwargs,
    ) -> Optional["LLMResponse"]:
        """L2 级联路由(任务感知的 FrugalGPT):按任务【实际复杂度】定起步档,再便宜→贵升级。

        改造要点(不再一律从最便宜档盲试):先估任务复杂度(complexity 不给则从 messages 估),
        映射出【最低能力档】——难任务直接从强档起步,跳过注定答不好的便宜档,省掉白试的一轮;
        简单任务仍从最便宜档起。合格判据的最小长度也随复杂度自适应收紧(难任务不接受一句话敷衍)。

        judge(response)->bool:自定义质量判据;缺省用 _default_answer_adequate。返回第一个
        合格答案(带 cascade_stage/cascade_escalated 元数据);全档都不合格则返回最后(最强)
        那档的答案;完全无可用提供商返回 None。每次调用都记进 call_history 供 L3 反哺。
        """
        if complexity is None:
            try:
                complexity = float(self._compute_complexity_score(messages, tools))
            except Exception:  # noqa: BLE001
                complexity = 0.5
        complexity = min(1.0, max(0.0, complexity))
        floor = self._capability_floor_for_complexity(complexity)
        ladder = self._cost_ordered_ladder(
            task_type,
            max_stages,
            require_multimodal,
            min_tier=floor,
        )
        if not ladder:
            logger.warning("级联路由:无可用提供商")
            return None
        # 合格门槛随复杂度自适应:难任务不接受一句话敷衍(最多抬到 ~24 字)。
        eff_min_chars = max(min_chars, int(round(complexity * 24)))
        logger.info(
            "级联路由:复杂度 %.2f → 能力档下限 %d,起步梯队 %s(min_chars=%d)",
            complexity,
            floor,
            [p for p, _ in ladder],
            eff_min_chars,
        )
        verdict = judge or (lambda r: self._default_answer_adequate(r, eff_min_chars))
        # 真流式:级联升级会作废上一档已流出的草稿(消费端清屏/掐断朗读重来)。
        _sink = kwargs.get("stream")
        last: Optional[LLMResponse] = None
        for stage, (provider, model) in enumerate(ladder):
            # 走哪条传输只在 _pick_adapter 判:直接取 self.adapters 的话,工具只在 Responses 上工作的型号
            # 会走进 chat/completions,工具被整批丢掉 —— 模型手里什么都没有,只能空口说「好的」。
            model = self._model_whose_tools_work(provider, model, tools)
            adapter = self._pick_adapter(provider, model, tools)
            if adapter is None:
                continue
            if _sink is not None and _sink.chars:
                _sink.reset()  # 上一档流出过内容 → 换档前作废
            try:
                resp = await adapter.chat(
                    messages,
                    model,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    **kwargs,
                )
            except Exception as exc:  # noqa: BLE001
                self._endpoint_lacks_responses(provider, adapter, exc)  # 记住,下一次就不走这条了
                logger.info("级联第 %d 档 %s:%s 调用失败,升级: %s", stage, provider, model, exc)
                self._record_call(provider, model, task_type, None, success=False)
                continue
            self._record_call(provider, model, task_type, resp, success=True)
            last = resp
            try:
                ok = bool(verdict(resp))
            except Exception:  # noqa: BLE001
                ok = True  # 判据自身出错不阻塞,视为合格
            if ok:
                resp.cascade_stage = stage
                resp.cascade_escalated = stage > 0
                self._last_provider = provider
                logger.info(
                    "级联路由:第 %d 档 %s:%s 合格返回 %s",
                    stage,
                    provider,
                    model,
                    "(便宜档一次命中)" if stage == 0 else "(升级后命中)",
                )
                return resp
            logger.info("级联第 %d 档 %s:%s 答案不合格,升级", stage, provider, model)
        if last is not None:
            last.cascade_stage = len(ladder) - 1
            last.cascade_escalated = len(ladder) > 1
        return last

    def _record_call(
        self, provider: str, model: str, task_type: TaskType, response: Optional["LLMResponse"], success: bool
    ) -> None:
        """统一记 call_history(供 L3 bandit 反哺决策),字段与既有 chat() 记录对齐,并补
        cost(成本感知排序用)。全程 try/except,绝不阻塞主流程。"""
        try:
            cfg = self.providers.get(provider)
            itok = int(getattr(response, "input_tokens", 0) or 0)
            otok = int(getattr(response, "output_tokens", 0) or 0)
            cost = 0.0
            if cfg:
                cost = (itok / 1000.0) * cfg.cost_per_1k_input + (otok / 1000.0) * cfg.cost_per_1k_output
            self.call_history.append(
                {
                    "provider": provider,
                    "model": model,
                    "task_type": task_type.value if hasattr(task_type, "value") else str(task_type),
                    "latency_ms": float(getattr(response, "latency_ms", 0.0) or 0.0),
                    "tokens": itok + otok,
                    "tokens_out": otok,
                    "cost": round(cost, 6),
                    "timestamp": time.time(),
                    "success": bool(success),
                }
            )
            if len(self.call_history) > 500:
                self.call_history = self.call_history[-500:]
            if cfg:
                if success:
                    cfg.success_count += 1
                    cfg.last_used = time.time()
                else:
                    cfg.error_count += 1
            # 任务成本账本:所有 LLM 调用都经此漏斗,顺手记进当前任务账单
            # (无在途账单时静默无操作;账本故障绝不反噬)。
            try:
                from core.task_cost_ledger import add_llm_usage

                add_llm_usage(provider, itok, otok, cost)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass

    # ─────────────────── L3 bandit 自适应排序 ───────────────────
    def _provider_stats(self, task_type: Optional[TaskType] = None) -> Dict[str, Dict[str, float]]:
        """从 call_history 聚合每个 provider 的表现:
        {provider: {calls, successes, latency_sum, cost_sum}}。task_type 给定时只统计
        该任务的调用(粒度更贴切);None 则统计全量历史(任务级样本不足时的兜底)。"""
        tt = task_type.value if hasattr(task_type, "value") else task_type
        stats: Dict[str, Dict[str, float]] = {}
        for rec in getattr(self, "call_history", None) or []:
            if tt is not None and rec.get("task_type") != tt:
                continue
            p = rec.get("provider")
            if not p:
                continue
            s = stats.setdefault(
                p, {"calls": 0.0, "successes": 0.0, "latency_sum": 0.0, "cost_sum": 0.0, "tokens_out_sum": 0.0}
            )
            s["calls"] += 1
            if rec.get("success"):
                s["successes"] += 1
            s["latency_sum"] += float(rec.get("latency_ms", 0.0) or 0.0)
            s["cost_sum"] += float(rec.get("cost", 0.0) or 0.0)
            s["tokens_out_sum"] += float(rec.get("tokens_out", 0.0) or 0.0)
        return stats

    def _bandit_score(
        self,
        name: str,
        stats: Dict[str, Dict[str, float]],
        total: int,
        *,
        latency_weight: float = 0.2,
        cost_weight: float = 0.1,
        verbosity_weight: float = 0.1,
        explore_c: float = 1.4,
    ) -> float:
        """UCB1 式打分:利用项(成功率 − 延迟/成本/啰嗦惩罚)＋ 探索项。未试过的 provider
        返回 +inf(乐观初始化,保证每个都至少被探索一次)。惩罚做相对归一化,避免任何
        单项的绝对量级压过成功率主信号。

        啰嗦惩罚(token 效率,Grok 4.5 的核心洞见):同样把事办成,平均输出 token
        越多的 provider 越吃亏——本地 CPU 上输出 token ≈ 等待秒数,云端 ≈ 账单。
        北极星是"任务总消耗",不是单次速度。"""
        s = stats.get(name)
        if not s or s["calls"] == 0:
            return float("inf")
        n = s["calls"]
        success_rate = s["successes"] / n
        avg_latency = s["latency_sum"] / n
        avg_cost = s["cost_sum"] / n
        avg_tokens_out = s.get("tokens_out_sum", 0.0) / n
        lat_pen = latency_weight * min(1.0, avg_latency / 5000.0)  # 5s 封顶
        cost_pen = cost_weight * min(1.0, avg_cost / 0.05)  # 0.05/次 封顶
        verb_pen = verbosity_weight * min(1.0, avg_tokens_out / 2000.0)  # 2k tok/次 封顶
        exploit = max(0.0, success_rate - lat_pen - cost_pen - verb_pen)
        explore = explore_c * math.sqrt(math.log(max(total, 1) + 1.0) / n)
        return exploit + explore

    BANDIT_MIN_SAMPLES: int = 5

    def _bandit_stats(
        self, task_type: Optional[TaskType] = None, *, min_samples: Optional[int] = None
    ) -> Tuple[Dict[str, Dict[str, float]], int]:
        """取 bandit 统计,带两级样本回退:任务级不足 → 退全量历史;全量也不足 → 返回空。

        这段回退逻辑原本只长在 ``_bandit_reorder`` 里。``select_brain_for_task`` 接实测
        表现时我把它**抄了一遍**,还把 5 写成了字面量,而这边是 ``min_samples`` 参数 ——
        两处一旦不同步就会出现"重排认为样本够、打分认为不够"的分裂。提成一个方法,
        阈值收敛到 ``BANDIT_MIN_SAMPLES`` 一处。

        Returns:
            ``(stats, total)``;``total == 0`` 表示样本不足,调用方应退回各自的静态行为。
        """
        floor = self.BANDIT_MIN_SAMPLES if min_samples is None else min_samples
        stats = self._provider_stats(task_type)
        total = int(sum(s["calls"] for s in stats.values()))
        if total < floor:
            stats = self._provider_stats(None)
            total = int(sum(s["calls"] for s in stats.values()))
            if total < floor:
                return {}, 0
        return stats, total

    def _bandit_reorder(
        self, candidates: List[str], task_type: Optional[TaskType] = None, *, min_samples: Optional[int] = None
    ) -> List[str]:
        """按 UCB1 打分对候选 provider 列表做自适应重排(表现好的上浮,同时保留探索)。
        冷启动零回归:GALAXY_BANDIT_ROUTING=false 关闭;任务级样本不足退回全量历史,
        全量也不足(< min_samples)则原样返回。稳定排序,同分保持传入顺序。"""
        if not candidates or os.environ.get("GALAXY_BANDIT_ROUTING", "true").lower() == "false":
            return candidates
        stats, total = self._bandit_stats(task_type, min_samples=min_samples)
        if not total:
            return list(candidates)
        scored = [self._bandit_score(n, stats, total) for n in candidates]
        # sorted 稳定:同分保持原相对顺序;-score 让高分(含 +inf 未试过)排前。
        order = sorted(range(len(candidates)), key=lambda i: -scored[i])
        return [candidates[i] for i in order]

    def routing_stats(self, task_type: Optional[TaskType] = None) -> List[Dict[str, Any]]:
        """可观测:导出每个 provider 的聚合表现 + 当前 bandit 分(供面板/诊断查看
        "反哺决策"的实际依据)。按 bandit 分降序。"""
        stats = self._provider_stats(task_type)
        total = int(sum(s["calls"] for s in stats.values()))
        out: List[Dict[str, Any]] = []
        for name, s in stats.items():
            n = s["calls"] or 1
            out.append(
                {
                    "provider": name,
                    "calls": int(s["calls"]),
                    "success_rate": round(s["successes"] / n, 4),
                    "avg_latency_ms": round(s["latency_sum"] / n, 1),
                    "avg_cost": round(s["cost_sum"] / n, 6),
                    "bandit_score": self._bandit_score(name, stats, total),
                }
            )
        out.sort(key=lambda d: -d["bandit_score"])
        # +inf 不便于 JSON 序列化,导出前替换为 None 标记"未试过/待探索"。
        for d in out:
            if d["bandit_score"] == float("inf"):
                d["bandit_score"] = None
        return out

    # ─────────────────── L4 模型名单自动同步(/models 端点对账) ───────────────────
    @staticmethod
    def _model_matches(configured: str, live_ids: "set") -> bool:
        """配置里的模型名是否仍能对应到端点实际返回的某个 id。做带边界的前缀匹配,
        以吃下版本后缀(gpt-5.6 ↔ gpt-5.6-2026-01)和 ollama 的 tag(gemma4:e2b ↔
        gemma4:e2b:latest / 同 root),但不至于 gpt-4 误配 gpt-4o。"""
        c = (configured or "").strip()
        if not c:
            return False
        if c in live_ids:
            return True
        croot = c.split(":")[0]
        for lid in live_ids:
            if lid == c or lid.startswith(c + "-") or c.startswith(lid + "-"):
                return True
            if lid.startswith(c + ":") or lid.split(":")[0] == croot:
                return True
        return False

    async def _fetch_live_models(self, name: str) -> Optional[List[str]]:
        """查询单个 provider 的模型名单端点(协议感知:ollama→/api/tags,
        anthropic→/models(x-api-key),其余 OpenAI 兼容→/models(Bearer))。
        返回实际可用的 id 列表;不可达/异常返回 None(与"端点返回空列表"区分开)。"""
        cfg = self.providers.get(name)
        adapter = self.adapters.get(name)
        if cfg is None or adapter is None or not cfg.base_url:
            return None
        base = cfg.base_url.rstrip("/")
        if isinstance(adapter, OllamaAdapter):
            url, headers = f"{base}/api/tags", {}
        elif isinstance(adapter, AnthropicAdapter):
            url = f"{base}/models"
            headers = {"x-api-key": cfg.api_key, "anthropic-version": "2023-06-01"}
        else:
            url = f"{base}/models"
            headers = {"Authorization": f"Bearer {cfg.api_key}"}
        try:
            async with httpx.AsyncClient(timeout=min(cfg.timeout or 10.0, 10.0)) as client:
                r = await client.get(url, headers=headers)
            if r.status_code != 200:
                logger.debug("模型名单同步:%s HTTP %s", name, r.status_code)
                return None
            data = r.json()
        except Exception as exc:  # noqa: BLE001
            logger.debug("模型名单同步:%s 查询失败: %s", name, exc)
            return None
        return self._parse_model_list(data)

    @staticmethod
    def _parse_model_list(data: Any) -> List[str]:
        """把不同端点形状统一解析成 id 列表:ollama {models:[{name}]}、
        OpenAI {data:[{id}]}、Anthropic {data:[{id}]}、或裸列表。"""
        ids: List[str] = []
        if isinstance(data, dict) and "models" in data:  # ollama /api/tags
            for m in data.get("models") or []:
                mid = (m.get("name") if isinstance(m, dict) else "") or ""
                if mid:
                    ids.append(mid)
            return ids
        items = data.get("data", data) if isinstance(data, dict) else data
        for it in items or []:
            if isinstance(it, dict):
                mid = it.get("id") or it.get("name") or ""
            elif isinstance(it, str):
                mid = it
            else:
                mid = ""
            if mid:
                ids.append(mid)
        return ids

    def _reconcile_one(self, name: str, live: List[str], *, apply: bool, max_add: int) -> Dict[str, Any]:
        """把单个 provider 的 cfg.models 与实际 live 名单对账。返回诊断报告;
        apply=True 时就地修正 cfg(剪掉失效项、补进新发现项、必要时改 default_model)。
        剪枝绝不把名单清空(端点抽风也不至于让 provider 失去所有模型)。"""
        cfg = self.providers[name]
        live_set = set(live)
        configured = list(cfg.models)
        valid = [m for m in configured if self._model_matches(m, live_set)]
        stale = [m for m in configured if m not in valid]
        # 新发现:live 里、当前配置尚未覆盖到的 id
        newly = [lid for lid in live if not any(self._model_matches(m, {lid}) for m in configured)]
        report = {
            "provider": name,
            "live_count": len(live),
            "configured": configured,
            "valid": valid,
            "stale": stale,
            "newly_available": newly[:max_add],
            "applied": False,
        }
        if not apply:
            return report
        new_models = valid + [m for m in newly[:max_add] if m not in valid]
        if not new_models:
            # 端点没给出任何能对应上的模型(可能鉴权失败/形状异常)→ 保守不动
            report["applied"] = False
            return report
        cfg.models = new_models
        if cfg.default_model not in new_models:
            cfg.default_model = new_models[0]
            report["default_model_repaired"] = cfg.default_model
        report["applied"] = True
        return report

    async def sync_model_lists(
        self, *, apply: bool = False, only: Optional[List[str]] = None, max_add: int = 20
    ) -> Dict[str, Any]:
        """L4 模型名单自动同步:对每个可用 provider 查询其 /models 端点,与硬编码的
        ProviderConfig.models 对账。apply=False(默认)只出对账报告;apply=True 就地
        剪掉失效模型、补进新发现模型、修复失效的 default_model。不可达的 provider
        跳过(不误删其配置名单)。并发查询,整体不阻塞。"""
        names = [
            n for n in (only or list(self.providers.keys())) if n in self.providers and self.providers[n].is_available()
        ]
        results = await asyncio.gather(*(self._fetch_live_models(n) for n in names), return_exceptions=True)
        reports: List[Dict[str, Any]] = []
        unreachable: List[str] = []
        for n, live in zip(names, results):
            if isinstance(live, Exception) or live is None:
                unreachable.append(n)
                continue
            reports.append(self._reconcile_one(n, live, apply=apply, max_add=max_add))
        return {
            "applied": apply,
            "checked": len(names),
            "reconciled": reports,
            "unreachable": unreachable,
        }

    # ───────── 统一调用入口 ─────────

    async def chat(
        self,
        messages: List[Dict],
        task_type: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        tools: Optional[List[Dict]] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        response_format: Optional[Dict] = None,
        auto_failover: bool = True,
        **kwargs,
    ) -> LLMResponse:
        """
        统一 Chat 接口，智能路由 + 故障转移

        Args:
            messages: 消息列表
            task_type: 任务类型 hint（可选，自动推断）
            provider: 强制指定提供商（可选）
            model: 强制指定模型（可选）
            tools: 工具列表
            temperature: 温度
            max_tokens: 最大 token
            response_format: 响应格式
            auto_failover: 是否自动故障转移
        """
        # PR-STABILITY-IDENTITY: Inject Agent identity into system prompt
        messages = self._inject_identity_to_messages(messages)

        # 1. 分类任务 + 复杂度评估（结构化向量）
        classified = self.classify_task(messages, task_type)
        cv = self._compute_complexity_vector(messages, tools)
        complexity = cv.weighted_score
        logger.info(f"任务分类: {classified.value} | 复杂度: {complexity} | 等级: {cv.tier.value}")

        # 2. 路由决策（综合任务类型 + 复杂度）
        decision = self.route(classified, provider, complexity_score=complexity)
        logger.info(f"路由决策: {decision.provider}:{decision.model} ({decision.reason})")

        # 如果用户强制指定了 model，覆盖
        if model:
            decision.model = model

        # 3. 尝试调用（带故障转移）
        tried_providers = []
        candidates = [f"{decision.provider}:{decision.model}", *decision.alternatives]
        candidates = candidates if provider or model else seeing_first(self, candidates, messages)

        # 真流式:failover 换 provider 前作废已流出的半截内容(消费端清屏重来)。
        _sink = kwargs.get("stream")

        for position, candidate in enumerate(candidates):
            prov_name, mdl = candidate.split(":", 1) if ":" in candidate else (candidate, None)
            if prov_name not in self.adapters:
                continue
            if mdl is None:
                mdl = self.providers[prov_name].default_model

            mdl = self._model_whose_tools_work(prov_name, mdl, tools)
            # 按**实际要用的**型号(mdl)判传输。传调用方强制指定的 model 的话,平时它是 None,
            # 「这个型号的工具只在 Responses 上工作」永远判不中 —— 工具整批丢掉,智能体两手空空。
            adapter = self._pick_adapter(prov_name, mdl, tools)
            tried_providers.append(prov_name)

            # 断路器检查
            cb = self.circuit_breakers.get(prov_name)
            if cb and not cb.allow_request():
                logger.info(f"断路器拒绝: {prov_name} (状态: {cb.state})")
                continue

            try:
                response = await adapter.chat(
                    messages=messages,
                    model=mdl,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    response_format=response_format,
                    **kwargs,
                )

                # 更新状态 + 断路器
                self.providers[prov_name].success_count += 1
                self.providers[prov_name].last_used = time.time()
                self.providers[prov_name].latency_avg_ms = (
                    self.providers[prov_name].latency_avg_ms * 0.8 + response.latency_ms * 0.2
                )
                if self.providers[prov_name].status in (ProviderStatus.DEGRADED, ProviderStatus.DOWN):
                    # DOWN 也要能被调用成功后清回 HEALTHY(冷却期过后 is_available()
                    # 已经放行让它重新当候选，调用真的成功了就该把状态本身也纠正过来，
                    # 而不是让 get_status()/面板一直显示"down"，直到进程重启为止)。
                    self.providers[prov_name].status = ProviderStatus.HEALTHY
                    self.providers[prov_name].error_count = 0
                    self.providers[prov_name].down_since = 0.0
                if cb:
                    cb.record_success()

                # PR86: 记录本次调用的 provider/model，供 OpenClawd 日志使用
                self._last_provider = prov_name
                self._last_model = mdl
                fallback_used = len(tried_providers) > 1
                if fallback_used:
                    logger.info(
                        "LLM 路由 fallback 生效 | 尝试顺序: %s -> 最终: %s:%s",
                        tried_providers[:-1],
                        prov_name,
                        mdl,
                    )

                # 记录成本（非阻塞，失败不影响主流程）
                try:
                    from core.cost_tracker import get_cost_tracker

                    prov_cfg = self.providers[prov_name]
                    get_cost_tracker().record(
                        provider=prov_name,
                        model=mdl,
                        input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens,
                        task_type=classified.value,
                        latency_ms=response.latency_ms,
                        success=True,
                        cost_per_1k_input=prov_cfg.cost_per_1k_input,
                        cost_per_1k_output=prov_cfg.cost_per_1k_output,
                    )
                except Exception as exc:
                    logger.warning("Exception suppressed: %s", exc)

                # 记录调用历史（含结构化复杂度）
                self.call_history.append(
                    {
                        "provider": prov_name,
                        "model": mdl,
                        "task_type": classified.value,
                        "complexity": complexity,
                        "model_tier": cv.tier.value,
                        "complexity_vector": cv.model_dump(),
                        "latency_ms": response.latency_ms,
                        "tokens": response.input_tokens + response.output_tokens,
                        "timestamp": time.time(),
                        "success": True,
                    }
                )
                if len(self.call_history) > 500:
                    self.call_history = self.call_history[-500:]

                logger.info(
                    f"LLM 调用成功: {prov_name}:{mdl} | "
                    f"{response.latency_ms:.0f}ms | "
                    f"{response.input_tokens}+{response.output_tokens} tokens"
                )
                return response

            except Exception as e:
                logger.debug("Fallback triggered: %s", e)
                if _sink is not None and _sink.chars:
                    try:
                        _sink.reset()  # 半截草稿作废,下一个候选重新流
                    except Exception:  # noqa: BLE001
                        pass
                if self._endpoint_lacks_responses(prov_name, adapter, e) and candidates.count(f"{prov_name}:{mdl}") < 2:
                    # 是这个地址(多半是中转站)没有 /responses:换同一家工具能用的型号,当场再来
                    candidates.insert(position + 1, f"{prov_name}:{mdl}")
                    tried_providers.pop()
                    continue
                self.providers[prov_name].error_count += 1
                self.providers[prov_name].last_error = str(e)
                if cb:
                    cb.record_failure()
                if self.providers[prov_name].error_count >= 5:
                    self.providers[prov_name].status = ProviderStatus.DOWN
                    self.providers[prov_name].down_since = time.time()
                else:
                    self.providers[prov_name].status = ProviderStatus.DEGRADED

                logger.warning(f"LLM 调用失败 [{prov_name}:{mdl}]: {e}")

                self.call_history.append(
                    {
                        "provider": prov_name,
                        "model": mdl,
                        "task_type": classified.value,
                        "timestamp": time.time(),
                        "success": False,
                        "error": str(e),
                    }
                )

                if not auto_failover:
                    raise

                continue

        from core.llm_unavailable_reply import unavailable_reply  # 优雅降级：回说明而不崩

        return LLMResponse(
            content=unavailable_reply(tried_providers),
            provider="none",
            model="none",
            input_tokens=0,
            output_tokens=0,
            tool_calls=None,
        )

    # ───────── JSON 模式快捷方法 ─────────

    async def chat_json(self, messages: List[Dict], schema_hint: str = "", **kwargs) -> Dict:
        """调用 LLM 并解析 JSON 响应"""
        if schema_hint:
            messages = list(messages)
            messages.append(
                {
                    "role": "user",
                    "content": f"请以 JSON 格式返回结果。结构: {schema_hint}",
                }
            )

        resp = await self.chat(messages, **kwargs)
        if getattr(resp, "provider", "") == "none":
            # 一个模型都没调通:content 是给人看的降级说明,不是模型的回答。原先拿它去 json.loads,
            # 每次记一条「chat_json 解析失败」,调用方再记一条「schema 校验失败」—— 两条都把原因说错了。
            # 没模型这件事 chat() 已经说过(每 10 分钟一次)。
            return {"error": resp.content, "unavailable": True}
        # 尝试从响应中提取 JSON
        text = resp.content.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
        try:
            return json.loads(text.strip())
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning(f"chat_json 解析失败: {e}，text[:200]={text[:200]}")
            return {"error": "JSON 解析失败", "raw": text[:500]}

    # ───────── 状态查询 ─────────

    def get_status(self) -> Dict[str, Any]:
        """获取路由器状态"""
        providers_status = {}
        for name, prov in self.providers.items():
            cb = self.circuit_breakers.get(name)
            providers_status[name] = {
                "status": prov.status.value,
                "models": prov.models,
                "default_model": prov.default_model,
                "success_count": prov.success_count,
                "error_count": prov.error_count,
                "latency_avg_ms": round(prov.latency_avg_ms, 1),
                "last_error": prov.last_error,
                "circuit_breaker": cb.to_dict() if cb else None,
            }

        recent = self.call_history[-20:]
        return {
            "total_providers": len(self.providers),
            "healthy_providers": sum(1 for p in self.providers.values() if p.status == ProviderStatus.HEALTHY),
            "providers": providers_status,
            "total_calls": len(self.call_history),
            "recent_calls": recent,
        }

    async def health_check(self) -> Dict[str, str]:
        """对所有提供商做健康检查"""
        results = {}
        for name, adapter in list(self.adapters.items()):
            try:
                await adapter.chat(
                    messages=[{"role": "user", "content": "ping"}],
                    model=self.providers[name].default_model,
                    max_tokens=5,
                )
                results[name] = "healthy"
                self.providers[name].status = ProviderStatus.HEALTHY
                self.providers[name].error_count = 0
            except Exception as e:
                logger.debug("Fallback triggered: %s", e)
                results[name] = f"error: {e}"
                self.providers[name].status = ProviderStatus.DOWN
                self.providers[name].down_since = time.time()
        return results

    # ───────── LLMManager 兼容接口 ─────────
    # 使 MultiLLMRouter 可以作为 LLMManager 的替代品使用，
    # 保持与 scheduler 和 chat.py 的接口兼容。

    def is_available(self) -> bool:
        """检查是否有可用的 LLM Provider"""
        return len(self.providers) > 0

    def get_default_model(self) -> str:
        """获取默认模型名"""
        if self.providers:
            first = next(iter(self.providers.values()))
            return first.default_model
        return "gpt-4o"

    def get_provider_status(self) -> list:
        """获取所有 Provider 状态（兼容 LLMManager 格式）"""
        result = []
        for name, prov in self.providers.items():
            result.append(
                {
                    "provider": name,
                    "model": prov.default_model,
                    "models": prov.models,
                    "source": "env/vault",
                    "active": prov.is_available(),
                    "available": prov.is_available(),
                    "supports_tools": prov.supports_tools,
                    "multimodal": prov.multimodal,
                    "env_key": prov.env_key,
                }
            )
        return result

    async def chat_completion(
        self,
        messages: list,
        tools: list = None,
        model_alias: str = None,
        task_type: str = None,
        **kwargs,
    ):
        """
        OpenAI 兼容的 chat completion 接口。
        内部调用 self.chat() 并将 LLMResponse 转为 OpenAI 格式，
        使 scheduler 等依赖 .choices[0].message 格式的模块无需修改。
        """
        resp = await self.chat(
            messages=messages,
            tools=tools,
            model=model_alias,
            task_type=task_type,
            **{
                k: v
                for k, v in kwargs.items()
                if k
                in (
                    "temperature",
                    "max_tokens",
                    "response_format",
                    "auto_failover",
                    "provider",
                    "tool_choice",
                )
            },
        )

        # 如果 raw_response 存在且有标准 OpenAI 格式，直接用它
        if resp.raw_response and "choices" in resp.raw_response:
            return _OpenAICompatResponse(resp.raw_response, resp.model)

        # 否则手动构建 OpenAI 兼容结构
        message_dict = {"role": "assistant", "content": resp.content}
        if resp.tool_calls:
            message_dict["tool_calls"] = resp.tool_calls

        return _OpenAICompatResponse(
            {
                "choices": [{"message": message_dict, "finish_reason": "stop"}],
                "model": resp.model,
                "usage": {
                    "prompt_tokens": resp.input_tokens,
                    "completion_tokens": resp.output_tokens,
                },
            },
            resp.model,
        )

    async def chat_with_tools(
        self,
        messages: List[Dict],
        task_type: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        tools: Optional[List[Dict]] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        **kwargs,
    ) -> LLMResponse:
        """
        工具感知聊天统一入口别名（PR-3 向后兼容）。

        与 UnifiedLLMRouter.chat_with_tools() 签名对齐，使调用方无论持有
        UnifiedLLMRouter 还是 MultiLLMRouter（降级场景）都可通过同一方法名
        发起工具感知聊天请求，无需在调用方做类型判断。

        直接委派到 self.chat()，保持与现有路由逻辑（provider 选择、故障转移）
        完全一致。
        """
        return await self.chat(
            messages=messages,
            task_type=task_type,
            provider=provider,
            model=model,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            **kwargs,
        )

    async def refresh_providers(self) -> Dict[str, Any]:
        """热刷新所有提供商 — 重新从环境变量/CredentialVault 扫描 Key

        当用户在 Dashboard 保存 API Key 后调用此方法，Router 即时感知变化。
        返回: {"added": [...], "removed": [...], "kept": [...], "total": N}
        """
        old_names = set(self.providers.keys())

        # 关闭所有现有 adapter 连接
        for adapter in list(self.adapters.values()):
            try:
                await adapter.close()
            except Exception as e:
                logger.debug(f"关闭 adapter 时出错: {e}")

        # 清空
        self.providers.clear()
        self.adapters.clear()
        self.circuit_breakers.clear()
        self._no_responses = frozenset()  # 地址可能换了,重新认一次

        # 重新发现——_discover_providers() 是同步方法,内部对 Ollama/OneAPI 等
        # 做阻塞 httpx.get(timeout=2~5s) 网络探测。refresh_providers() 本身是
        # async 方法,若直接同步调用,会在探测耗时的整个窗口内冻结共享事件循环，
        # 期间任何其它并发请求(包括完全无关的轻量端点)都会被阻塞排队——这正是
        # "保存模型 API Key 后其它请求集体卡几秒"的根因。offload 到线程,不阻塞
        # 事件循环。
        await asyncio.to_thread(self._discover_providers)

        # 为新发现的提供商创建断路器
        for name in self.providers:
            self.circuit_breakers[name] = ProviderCircuitBreaker(name)

        new_names = set(self.providers.keys())
        added = new_names - old_names
        removed = old_names - new_names
        kept = new_names & old_names

        logger.info(
            f"LLM 路由器已刷新: 新增 {list(added)}, 移除 {list(removed)}, "
            f"保留 {list(kept)}, 总计 {len(self.providers)} 个提供商"
        )
        return {
            "added": list(added),
            "removed": list(removed),
            "kept": list(kept),
            "total": len(self.providers),
        }

    async def close(self):
        for adapter in list(self.adapters.values()):
            await adapter.close()


class _OpenAICompatResponse:
    """
    将 dict 包装为 OpenAI SDK 风格的响应对象，
    支持 response.choices[0].message.content / .tool_calls 访问。
    """

    def __init__(self, data: dict, model: str = ""):
        self._data = data
        self.model = model or data.get("model", "")
        self.choices = [_OpenAICompatChoice(c) for c in data.get("choices", [])]
        usage = data.get("usage", {})
        self.usage = _OpenAICompatUsage(usage) if usage else None


class _OpenAICompatUsage:
    def __init__(self, data: dict):
        self.prompt_tokens = data.get("prompt_tokens", 0)
        self.completion_tokens = data.get("completion_tokens", 0)
        self.total_tokens = self.prompt_tokens + self.completion_tokens


class _OpenAICompatChoice:
    def __init__(self, data: dict):
        msg = data.get("message", {})
        self.message = _OpenAICompatMessage(msg)
        self.finish_reason = data.get("finish_reason", "stop")


class _OpenAICompatMessage:
    def __init__(self, data: dict):
        self.role = data.get("role", "assistant")
        self.content = data.get("content", "")
        raw_tool_calls = data.get("tool_calls")
        if raw_tool_calls:
            self.tool_calls = [_OpenAICompatToolCall(tc) for tc in raw_tool_calls]
        else:
            self.tool_calls = None


class _OpenAICompatToolCall:
    def __init__(self, data: dict):
        self.id = data.get("id", "")
        self.type = data.get("type", "function")
        func = data.get("function", {})
        self.function = _OpenAICompatFunction(func)


class _OpenAICompatFunction:
    def __init__(self, data: dict):
        self.name = data.get("name", "")
        self.arguments = data.get("arguments", "{}")


# ───────────────────── 单例 ─────────────────────

_router_instance: Optional[MultiLLMRouter] = None


def get_llm_router() -> MultiLLMRouter:
    global _router_instance
    if _router_instance is None:
        _router_instance = MultiLLMRouter()
    return _router_instance


async def refresh_llm_router() -> Dict[str, Any]:
    """便捷函数：刷新全局 LLM 路由器的提供商列表"""
    router = get_llm_router()
    return await router.refresh_providers()


# ── 后台刷新调度(保存配置路由的快速返回依赖此处)──────────────────────────
# 根因(Windows 真机日志实证):POST /api/config 此前同步 await refresh_llm_router()
# ——内部对 Ollama/OneAPI 等做 2~5s/个的真实网络探测,离线机器上整个刷新轻松
# 超过 8s。而 Electron 主进程 fetchWithRetry 的单次尝试硬上限恰是 8s(abort 后
# 2.5s 重试、60s 总预算)——于是保存请求永远在"后端还没答完就被掐断重发"里
# 打转:面板卡在「保存中…/仍在保存中」直至 60s 预算耗尽报错;每次 abort 都留下
# 一个已断开的连接,后端稍后写响应体就炸出 "Cannot call write() when UVStream
# is closing"(与断开写错误连锁,时间线完全吻合)。
# 修复:保存路由只【调度】刷新立即返回;需要刷新结果的端点(verify-provider)
# 用 wait_llm_router_refresh() 有界等待,两边都不会无限悬挂。
_refresh_task: Optional["asyncio.Task"] = None


def schedule_llm_router_refresh() -> "asyncio.Task":
    """在后台调度一次路由器热刷新(去重:已有进行中的任务则直接复用)。"""
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        return _refresh_task

    async def _run():
        try:
            return await refresh_llm_router()
        except Exception as exc:  # noqa: BLE001 — 后台任务,异常只记日志不上抛
            logger.warning("LLM 路由后台刷新失败(下次保存/探测会重试): %s", exc)
            return None

    _refresh_task = asyncio.get_running_loop().create_task(_run())
    return _refresh_task


async def wait_llm_router_refresh(timeout: float = 8.0) -> bool:
    """有界等待进行中的后台刷新完成;无进行中任务视为已完成。

    返回 True=刷新已完成(或本就没有待完成的刷新);False=超时仍未完成
    (shield 保护任务本体继续在后台跑完,不因等待方超时而被取消)。
    """
    task = _refresh_task
    if task is None or task.done():
        return True
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout)
        return True
    except asyncio.TimeoutError:
        return False
