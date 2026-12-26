"""
core.hardware_aware_multimodal_router — 硬件感知多模态优先路由器
=========================================================================

对 multi_llm_router.py 的全新增强层。不改变现有路由逻辑，而是在其上
叠加硬件感知和多模态优先策略。

核心设计原则（你要求的）：
1. 原生多模态优先 — 有图片/视频/音频输入时优先选多模态模型
2. 本地 + API 混合为主 — 本地可用时优先本地，API兜底
3. 各种大模型 API 为后备
4. 本地大模型连通 HuggingFace — 想要什么直接下

借鉴的 GitHub 项目最佳实践：
- llama.cpp: CPU/GPU 混合推理、层卸载
- vLLM: PagedAttention 显存管理、continuous batching
- SGLang: RadixAttention 前缀缓存、speculative decoding
- Ollama: 本地模型托管体验

路由决策层次：
    Task Type → Multimodal? → Local Available? → GPU Fit? → Provider Select
        ↓              ↓              ↓              ↓              ↓
    classify     check image/    check Ollama/    Hardware      最终选择
    task type    video/audio     HF local        Profiler
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from core.provider_registry import default_model

logger = logging.getLogger("Galaxy.HAMRouter")


def _ollama_base_url() -> str:
    """读 OLLAMA_URL 并兜底补全协议头——收口到 core.ollama_endpoint 唯一属主。"""
    from core.ollama_endpoint import resolve_ollama_base_url

    return resolve_ollama_base_url()


# ---------------------------------------------------------------------------
# Source Type — 模型来源类型
# ---------------------------------------------------------------------------


class SourceType(str, Enum):
    """模型来源类型 — 决定优先级"""

    LOCAL_MULTIMODAL = "local_multimodal"  # 本地多模态（最高优先级）
    LOCAL_LLM = "local_llm"  # 本地文本模型
    API_MULTIMODAL = "api_multimodal"  # API 多模态（GPT-4V等）
    API_LLM = "api_llm"  # API 文本模型
    HF_DOWNLOADABLE = "hf_downloadable"  # HuggingFace 可下载
    ONEAPI_AGGREGATOR = "oneapi_aggregator"  # OneAPI 聚合层


# ---------------------------------------------------------------------------
# Routing Strategy — 路由策略
# ---------------------------------------------------------------------------


class RoutingStrategy(str, Enum):
    """路由策略模式"""

    MULTIMODAL_LOCAL_FIRST = "multimodal_local_first"  # 你要求的主策略
    COST_OPTIMIZED = "cost_optimized"  # 成本优先
    SPEED_OPTIMIZED = "speed_optimized"  # 速度优先
    LOCAL_ONLY = "local_only"  # 纯本地（隐私模式）
    API_ONLY = "api_only"  # 纯API（无GPU模式）


# ---------------------------------------------------------------------------
# Hardware-Aware Routing Decision
# ---------------------------------------------------------------------------


@dataclass
class HARoutingDecision:
    """硬件感知路由决策"""

    provider: str
    model: str
    source_type: SourceType
    reason: str
    tier: str  # GPU_FULL / GPU_QUANTIZED / CPU / REMOTE
    quantization: str  # none / q4 / q8
    alternatives: List[str] = field(default_factory=list)
    estimated_vram_mb: int = 0
    estimated_latency_ms: int = 0


# ---------------------------------------------------------------------------
# 新路由偏好表 — 多模态优先、本地优先
# ---------------------------------------------------------------------------

# 任务类型 → 来源优先级（MULTIMODAL_LOCAL_FIRST 策略）
MULTIMODAL_LOCAL_FIRST_PREFERENCES: Dict[str, List[Tuple[SourceType, List[str]]]] = {
    # 视觉任务：本地VLM > API多模态 > 本地LLM > API
    "vision": [
        (SourceType.LOCAL_MULTIMODAL, ["ollama_vlm", "hf_llava", "hf_bakllava"]),
        (SourceType.API_MULTIMODAL, ["openai", "anthropic", "google", "zhipu"]),
        (SourceType.LOCAL_LLM, ["ollama", "hf_qwen2"]),
        (SourceType.API_LLM, ["openai", "anthropic", "google"]),
    ],
    # 语音任务：本地ASR > API
    "asr": [
        (SourceType.LOCAL_MULTIMODAL, ["hf_whisper"]),
        (SourceType.API_MULTIMODAL, ["openai"]),
    ],
    # 编码任务：本地优先（代码敏感）
    "coding": [
        (SourceType.LOCAL_LLM, ["ollama", "hf_qwen2", "hf_codellama"]),
        (SourceType.API_LLM, ["deepseek", "anthropic", "openai", "qwen"]),
        (SourceType.ONEAPI_AGGREGATOR, ["oneapi"]),
    ],
    # 推理任务：API优先（需要强模型）
    "reasoning": [
        (SourceType.API_LLM, ["anthropic", "openai", "google", "deepseek"]),
        (SourceType.LOCAL_LLM, ["ollama", "hf_qwen2"]),
    ],
    # 快速响应：本地优先（低延迟）
    "fast_response": [
        (SourceType.LOCAL_LLM, ["ollama", "hf_qwen2"]),
        (SourceType.API_LLM, ["deepseek", "groq", "google"]),
    ],
    # 通用任务：本地+API混合
    "general": [
        (SourceType.LOCAL_LLM, ["ollama", "hf_qwen2"]),
        (SourceType.API_LLM, ["openai", "anthropic", "deepseek", "google"]),
        (SourceType.ONEAPI_AGGREGATOR, ["oneapi"]),
    ],
    # Agent控制：需要工具调用
    "agent_control": [
        (SourceType.API_LLM, ["anthropic", "openai", "deepseek"]),
        (SourceType.LOCAL_LLM, ["ollama"]),
    ],
}

# ---------------------------------------------------------------------------
# Hardware-Aware Multimodal Router
# ---------------------------------------------------------------------------


class HardwareAwareMultimodalRouter:
    """硬件感知多模态优先路由器

    设计为 MultiLLMRouter 的装饰增强层，不改变原有接口。
    OpenClawd 先调用此路由器获取策略建议，再传给 MultiLLMRouter 执行。

    使用方式:
        ha_router = HardwareAwareMultimodalRouter()
        decision = await ha_router.route(task_type, messages, has_multimodal_input)
        # decision 包含 provider / model / source_type / tier
    """

    def __init__(self):
        self.strategy = RoutingStrategy.MULTIMODAL_LOCAL_FIRST
        # 构造在事件循环里(openclawd 懒加载单例):这里不做任何 I/O —— 原先同步探一次 Ollama(2 秒超时)
        # 并 import huggingface_hub。Ollama 在不在由第一次扫描来定(异步路径放线程,同步路径见下)。
        self._hf_available = self._check_hf_hub()
        self._ollama_available = False
        self._local_models: Dict[str, Any] = {}
        self._last_refresh = 0.0
        self._refreshing = threading.Lock()

    # ── 可用性检查 ──

    @staticmethod
    def _check_hf_hub() -> bool:
        return importlib.util.find_spec("huggingface_hub") is not None  # 只看装没装,不 import

    @staticmethod
    def _check_ollama() -> bool:
        """检查 Ollama 是否可用"""
        try:
            import httpx

            base = _ollama_base_url()
            resp = httpx.get(f"{base}/api/tags", timeout=2.0)
            return resp.status_code == 200
        except Exception:
            return False

    # ── 核心路由方法 ──

    async def route(
        self,
        task_type: str,
        messages: List[Dict],
        has_multimodal_input: bool = False,
        preferred_source: Optional[SourceType] = None,
        **kwargs,
    ) -> HARoutingDecision:
        """
        硬件感知多模态优先路由

        Args:
            task_type: 任务类型 (vision/asr/coding/reasoning/fast_response/general/...)
            messages: 对话消息
            has_multimodal_input: 是否包含图片/视频/音频输入
            preferred_source: 用户指定的来源类型

        Returns:
            HARoutingDecision — 包含 provider/model/source_type/tier 等
        """
        # 1. 获取硬件画像
        try:
            from core.hardware_compute_profiler import get_compute_profile_sync

            profile = get_compute_profile_sync()
        except Exception as exc:
            logger.debug("Fallback triggered: %s", exc)
            profile = None

        # 2. 获取本地模型列表
        local_models = await self._scan_local_models()

        # 3. 确定策略偏好顺序
        preferences = MULTIMODAL_LOCAL_FIRST_PREFERENCES.get(task_type, MULTIMODAL_LOCAL_FIRST_PREFERENCES["general"])

        # 4. 如果有用户指定来源，提升到最前
        if preferred_source:
            preferences = self._reorder_by_source(preferences, preferred_source)

        # 5. 遍历偏好顺序，找到第一个可用的
        for source_type, providers in preferences:
            decision = await self._try_source(
                source_type, providers, task_type, profile, local_models, has_multimodal_input
            )
            if decision:
                return decision

        # 6. 全部失败 — fallback 到 API
        logger.warning("All local sources exhausted, falling back to API")
        return HARoutingDecision(
            provider="openai",
            model=default_model("openai"),
            source_type=SourceType.API_LLM,
            reason="All local sources exhausted, API fallback",
            tier="remote_api",
            quantization="none",
        )

    # ── 来源尝试 ──

    async def _try_source(
        self,
        source_type: SourceType,
        providers: List[str],
        task_type: str,
        profile: Optional[Any],
        local_models: Dict[str, Any],
        has_multimodal: bool,
    ) -> Optional[HARoutingDecision]:
        """尝试一个来源类型"""

        if source_type == SourceType.LOCAL_MULTIMODAL:
            # 检查本地多模态模型
            vlm_models = local_models.get("vlm", [])
            if vlm_models:
                model = vlm_models[0]
                return HARoutingDecision(
                    provider="local_vlm",
                    model=model["name"],
                    source_type=SourceType.LOCAL_MULTIMODAL,
                    reason=f"Local multimodal model available: {model['name']}",
                    tier=profile.recommended_tier.value if profile else "gpu_full",
                    quantization=profile.recommended_quantization if profile else "none",
                    estimated_vram_mb=model.get("size_mb", 4000),
                )
            # 检查是否可以下载
            if self._hf_available and profile and profile.can_run_local_multimodal:
                return HARoutingDecision(
                    provider="hf_download",
                    model="llava-v1.5-7b-q4",
                    source_type=SourceType.HF_DOWNLOADABLE,
                    reason="VLM can be downloaded from HuggingFace",
                    tier=profile.recommended_tier.value if profile else "gpu_quantized",
                    quantization="q4",
                    estimated_vram_mb=4000,
                )

        elif source_type == SourceType.LOCAL_LLM:
            # 检查 Ollama
            if self._ollama_available:
                tier = profile.recommended_tier.value if profile else "gpu_full"
                quant = profile.recommended_quantization if profile else "none"
                return HARoutingDecision(
                    provider="ollama",
                    model=self._select_ollama_model(task_type, profile),
                    source_type=SourceType.LOCAL_LLM,
                    reason=f"Ollama local | tier={tier} quant={quant}",
                    tier=tier,
                    quantization=quant,
                )
            # 检查 HF 本地模型
            llm_models = local_models.get("llm", [])
            if llm_models:
                model = llm_models[0]
                return HARoutingDecision(
                    provider="hf_local",
                    model=model["name"],
                    source_type=SourceType.LOCAL_LLM,
                    reason=f"HF local model: {model['name']}",
                    tier=profile.recommended_tier.value if profile else "cpu_avx2",
                    quantization=model.get("quantization", "none"),
                )
            # 可以下载
            if self._hf_available and profile and profile.can_run_local_llm:
                return HARoutingDecision(
                    provider="hf_download",
                    model="qwen2-7b-instruct-q4",
                    source_type=SourceType.HF_DOWNLOADABLE,
                    reason="LLM can be downloaded from HuggingFace",
                    tier=profile.recommended_tier.value if profile else "gpu_quantized",
                    quantization="q4",
                    estimated_vram_mb=4500,
                )

        elif source_type == SourceType.API_MULTIMODAL:
            # 多模态 API — GPT-4V, Claude, Gemini
            return HARoutingDecision(
                provider="openai",
                model=default_model("openai"),
                source_type=SourceType.API_MULTIMODAL,
                reason="API multimodal",
                tier="remote_api",
                quantization="none",
            )

        elif source_type == SourceType.API_LLM:
            # API 文本模型
            return HARoutingDecision(
                provider="openai",
                model=default_model("openai"),
                source_type=SourceType.API_LLM,
                reason="API LLM fallback",
                tier="remote_api",
                quantization="none",
            )

        return None

    # ── 辅助方法 ──

    async def _scan_local_models(self) -> Dict[str, List[Dict]]:
        """扫描本地可用模型"""
        now = time.time()
        if now - self._last_refresh < 60 and self._local_models:
            return self._local_models

        # _ollama_available 只在 __init__ 探测一次:若路由器在 Ollama 完全起
        # 来之前就被实例化(单例、启动早期常见),之后就会【永久】判定 Ollama
        # 不可用,整个进程生命周期都跳过本地、直接落到 HF/API —— 这里跟着同一
        # 60s 缓存周期一起刷新,而不是只信构造时那一次性探测。
        # _check_ollama 是同步探测(socket/httpx),放线程,别在 async 里阻塞循环。
        self._ollama_available = await asyncio.to_thread(self._check_ollama)

        models: Dict[str, List[Dict]] = {"llm": [], "vlm": [], "asr": [], "embedding": []}

        # 扫描 Ollama 模型
        if self._ollama_available:
            try:
                import httpx

                base = _ollama_base_url()
                # async 方法里同步 httpx.get 会阻塞事件循环——用 AsyncClient。
                async with httpx.AsyncClient(timeout=3.0) as client:
                    resp = await client.get(f"{base}/api/tags")
                if resp.status_code == 200:
                    for m in resp.json().get("models", []):
                        models["llm"].append(
                            {
                                "name": m["name"],
                                "source": "ollama",
                                "size_mb": m.get("size", 0) // (1024 * 1024),
                            }
                        )
            except Exception as exc:
                logger.warning("Exception suppressed: %s", exc)

        # 扫描 HF 本地模型
        try:
            from core.huggingface_model_manager import get_hf_model_manager

            hf_mgr = get_hf_model_manager()
            for entry in hf_mgr.list_local_models():
                models.setdefault(entry.family.value, []).append(
                    {
                        "name": entry.model_id,
                        "source": "huggingface",
                        "size_mb": entry.size_mb,
                        "quantization": entry.quantization,
                    }
                )
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)

        self._local_models = models
        self._last_refresh = now
        return models

    @staticmethod
    def _select_ollama_model(task_type: str, profile: Optional[Any]) -> str:
        """选 Ollama 模型:优先用户在克隆界面已选定/已拉取的主脑(OLLAMA_MODEL)，
        不按硬件重新猜——猜出的 tag 很可能从未被下载过(如猜 12b 但用户机器只
        拉了 e2b),一猜就 404。只有从未选过主脑(env 为空)时才退回硬件推荐。"""
        env_model = os.environ.get("OLLAMA_MODEL", "").strip()
        if env_model:
            return env_model
        if profile:
            if profile.max_model_size_mb > 8000:
                # 大显存 (8GB+) → Gemma 4 12B
                return "gemma4:12b"
            elif profile.max_model_size_mb > 4000:
                # 中等显存 (4-8GB) → Gemma 4 4B 或 MiniCPM-o 4.5
                if task_type == "multimodal":
                    return "openbmb/minicpm-o4.5"  # Ollama 真实 tag（带命名空间）
                return "gemma4:e4b"
            elif profile.max_model_size_mb > 2000:
                # 较小显存 (2-4GB) → Gemma 4 2B
                return "gemma4:e2b"
            else:
                # 小显存 (<2GB) → Gemma 4 2B (量化版)
                return "gemma4:e2b"
        return "gemma4:12b"  # 默认

    @staticmethod
    def _reorder_by_source(
        preferences: List[Tuple[SourceType, List[str]]], target: SourceType
    ) -> List[Tuple[SourceType, List[str]]]:
        """将指定来源提升到最前"""
        result = []
        for st, provs in preferences:
            if st == target:
                result.insert(0, (st, provs))
            else:
                result.append((st, provs))
        return result

    # ── 同步接口（供 OpenClawd._select_multimodal_route 调用）──

    def _scan_local_models_sync(self) -> Dict[str, List[Dict]]:
        """同步扫描本地模型，优先使用缓存（60s TTL）。

        在事件循环线程里被调(``OpenClawd._select_multimodal_route`` 是同步的)时**不做 I/O**:
        照用手上的缓存(第一次是空的 = 本机这一层先不给建议,交给 MultiLLMRouter),过期了让一根
        后台线程去刷。所有者真机日志:「事件循环被卡住 2.2 秒 —— 卡在 _scan_local_models_sync」。
        """
        now = time.time()
        if now - self._last_refresh < 60 and self._local_models:
            return self._local_models
        if _on_event_loop():
            self._refresh_in_background()
            return self._local_models
        return self._scan_now()

    def _refresh_in_background(self) -> None:
        if self._refreshing.locked():
            return

        def _run() -> None:
            if not self._refreshing.acquire(blocking=False):
                return
            try:
                self._scan_now()
                from core.hardware_compute_profiler import get_compute_profile_sync

                get_compute_profile_sync()  # 顺手把硬件画像算好(首次会 import torch,几秒)
            except Exception:  # noqa: BLE001 — 刷不出来下次再刷
                logger.debug("本机模型后台刷新失败", exc_info=True)
            finally:
                self._refreshing.release()

        threading.Thread(target=_run, name="ha-router-refresh", daemon=True).start()

    def _scan_now(self) -> Dict[str, List[Dict]]:
        now = time.time()
        self._ollama_available = self._check_ollama()  # 与异步路径一样每个缓存周期重探,Ollama 晚起也认得出
        models: Dict[str, List[Dict]] = {"llm": [], "vlm": [], "asr": [], "embedding": []}

        if self._ollama_available:
            try:
                import httpx

                # 修复:原来硬编码 http://localhost:11434，未使用 _ollama_base_url() 兜底。
                # 用户自定义 OLLAMA_URL（尤其只填 host:port 无协议头）时，同步路径永远
                # 探测不到 Ollama，导致本地模型列表为空、路由直接落到 API。
                base = _ollama_base_url()
                resp = httpx.get(f"{base}/api/tags", timeout=3.0)
                if resp.status_code == 200:
                    for m in resp.json().get("models", []):
                        models["llm"].append(
                            {
                                "name": m["name"],
                                "source": "ollama",
                                "size_mb": m.get("size", 0) // (1024 * 1024),
                            }
                        )
            except Exception:
                pass

        try:
            from core.huggingface_model_manager import get_hf_model_manager

            hf_mgr = get_hf_model_manager()
            for entry in hf_mgr.list_local_models():
                models.setdefault(entry.family.value, []).append(
                    {
                        "name": entry.model_id,
                        "source": "huggingface",
                        "size_mb": entry.size_mb,
                        "quantization": entry.quantization,
                    }
                )
        except Exception:
            pass

        self._local_models = models
        self._last_refresh = now
        return models

    def _try_source_sync(
        self,
        source_type: SourceType,
        providers: List[str],
        task_type: str,
        profile: Optional[Any],
        local_models: Dict[str, Any],
        has_multimodal: bool,
    ) -> Optional[HARoutingDecision]:
        """同步版来源尝试（仅本地，不含 I/O）。"""
        if source_type == SourceType.LOCAL_MULTIMODAL:
            vlm_list = local_models.get("vlm", [])
            if vlm_list:
                m = vlm_list[0]
                return HARoutingDecision(
                    provider="local_vlm",
                    model=m["name"],
                    source_type=SourceType.LOCAL_MULTIMODAL,
                    reason="local VLM available (hardware-aware)",
                    tier="local",
                    quantization="none",
                )
        elif source_type == SourceType.LOCAL_LLM:
            if self._ollama_available and local_models.get("llm"):
                model_name = self._select_ollama_model(task_type, profile)
                return HARoutingDecision(
                    provider="ollama",
                    model=model_name,
                    source_type=SourceType.LOCAL_LLM,
                    reason=f"Ollama local: {model_name} (hardware-aware)",
                    tier="local",
                    quantization="none",
                )
        return None

    def route_hint_sync(
        self,
        task_type: str = "general",
        has_multimodal_input: bool = False,
    ) -> Optional[HARoutingDecision]:
        """同步路由提示 — 供 OpenClawd._select_multimodal_route() 调用。

        若本地（Ollama/HF VLM）有可用资源，返回本地路由决策；
        否则返回 None，让 MultiLLMRouter 继续完成 API 路由。
        """
        try:
            from core.hardware_compute_profiler import get_compute_profile_sync, get_hardware_profiler

            # 事件循环里只读算好的画像(首次算要 import torch、问显卡);没有就由后台刷新顺手算
            profile = get_hardware_profiler().latest if _on_event_loop() else get_compute_profile_sync()
        except Exception:
            profile = None

        local_models = self._scan_local_models_sync()
        preferences = MULTIMODAL_LOCAL_FIRST_PREFERENCES.get(task_type, MULTIMODAL_LOCAL_FIRST_PREFERENCES["general"])

        for source_type, providers in preferences:
            if source_type in (SourceType.API_LLM, SourceType.API_MULTIMODAL, SourceType.ONEAPI_AGGREGATOR):
                break  # 本地资源耗尽，交还给 MultiLLMRouter
            decision = self._try_source_sync(
                source_type, providers, task_type, profile, local_models, has_multimodal_input
            )
            if decision is not None:
                return decision

        return None

    # ── 快捷方法 ──


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


# ── 全局单例 ──

_ha_router: Optional[HardwareAwareMultimodalRouter] = None


def get_ha_router() -> HardwareAwareMultimodalRouter:
    global _ha_router
    if _ha_router is None:
        _ha_router = HardwareAwareMultimodalRouter()
    return _ha_router


# ── Sentinel ──

HARDWARE_AWARE_MULTIMODAL_ROUTER_SENTINEL: str = (
    "HARDWARE_AWARE_MULTIMODAL_ROUTER_V1: core/hardware_aware_multimodal_router.py | "
    "Multimodal-local-first, hardware-aware, HuggingFace-integrated routing. "
    "Routing priority: local_multimodal > api_multimodal > local_llm > api_llm > hf_downloadable. "
    "Inspired by llama.cpp offload + vLLM memory management + Ollama UX."
)
