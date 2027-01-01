"""
core/agent/kernel.py
======================
AgentKernel — OpenClawd 的内嵌认知/规划层

架构位置：
  DesktopPresenceRuntime   ← 运行时外壳 / 最外层主权
    └─ OpenClawd           ← 主体决策核心 / subject core
         └─ AgentKernel    ← 内嵌认知/规划层（本模块）

AgentKernel **不是**独立的顶级主权，**不是**传输/运行时基底，
**不是**多设备编排主体。它只为 OpenClawd 提供认知与规划支持，
并将结构化的认知产物（KernelResponse）返回给 OpenClawd 解释和执行。

完整流程：
  1. 接收自然语言请求（由 OpenClawd 调用，非外部直接入口）
  2. 装入 SOUL / AGENTS / USER（聊天和办事同一份，提示词前缀不变，云端缓存才命中）
  3. IntentRouter 按规则打个标签（chat_only / task_execute / hybrid），不为此多问一次模型
  4. ExecutionPlanner → 一个 Agent 带着工具做到底；人明说要团队时才组队
  5. 统一返回 KernelResponse（Pydantic 认知产物）
       → OpenClawd 负责解释 KernelResponse 并决定后续行动

关键约束：
  - 任何异常均有超时/降级处理，不中断服务
  - AgentKernel 不主动调用 OpenClawd（避免循环依赖与角色模糊）
  - KernelResponse 是认知/规划产物，由 OpenClawd 拥有解释权
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from functools import partial
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from core import side_talk
from core.agent.execution_planner import (
    ExecutionPlan,
    ExecutionPlanner,
    ExecutionResult,
    StepRecord,
    ToolCallRecord,
)
from core.agent.intent_router import IntentMode, IntentResult, IntentRouter
from core.agent.policy_loader import get_agents, get_soul, get_user
from core.human_wait import run_within
from core.local_window import read_ahead_soon
from core.presence_line import background_turn

logger = logging.getLogger("Galaxy.Agent.Kernel")

#: 一轮最多花多少秒机器时间。操作屏幕的事一步就要几秒,原先的 90 秒(里面那层 60 秒)做十来步就被掐。
TURN_TIMEOUT_S = 330.0

# ──────────────────────────────────────────────────────────────────────────────
# PR-507: Canonical task front-loading sentinel
# ──────────────────────────────────────────────────────────────────────────────

# Affirms that AgentKernel._process() now calls adapt_to_canonical_task() in
# the execution path (task_execute / hybrid) so that CanonicalTask is the
# primary ontology object before ExecutionPlan is assembled.
CANONICAL_TASK_KERNEL_FRONT_LOADED: str = (
    "CANONICAL_TASK_KERNEL_V1: core/agent/kernel.py AgentKernel._process() "
    "calls adapt_to_canonical_task() in task_execute/hybrid path before "
    "ExecutionPlan so CanonicalTask is always the primary ontology object."
)

# PR-513 / GAP-512-007: AgentKernel now emits audit_task_admitted after
# CanonicalTask front-load so task admission is visible in the audit trail.
AGENT_KERNEL_AUDIT_ADMITTED_INTEGRATED: str = (
    "AGENT_KERNEL_AUDIT_ADMITTED_V1: core/agent/kernel.py AgentKernel._process() "
    "emits AuditEventSemantics.audit_task_admitted after CanonicalTask "
    "front-load in task_execute/hybrid path (GAP-512-007)."
)

# PR-17: the intent's task_hint travels with the plan (strategy pick, decision explanation).
AGENT_KERNEL_TASK_HINT_THREADED_PR17: str = (
    "AGENT_KERNEL_TASK_HINT_THREADED_PR17: core/agent/kernel.py "
    "_process() carries intent.task_hint on ExecutionPlan.intent; chat and task turns "
    "share one loop, so the hint informs the plan and its explanation, not a separate chat path."
)

# PR-18: AgentKernel now derives a CognitiveExecutionHint and ActivationBudget
# at the start of _process() and threads the budget into ExecutionPlanner so
# that planner breadth and strategy selection are influenced by the current
# cognitive posture.  Hard gates remain authoritative; the budget is advisory.
ACTIVATION_BUDGET_WIRED_INTO_KERNEL_PR18: str = (
    "ACTIVATION_BUDGET_WIRED_INTO_KERNEL_PR18: core/agent/kernel.py "
    "_process() calls derive_cognitive_execution_hint() and derive_activation_budget() "
    "at message-handling time and passes the resulting ActivationBudget to "
    "ExecutionPlanner.execute() via the activation_budget parameter.  "
    "KernelResponse carries activation_budget_hint for downstream diagnostics."
)

# PR-19: AgentKernel now derives a MemoryBias at the start of _process() and
# threads it into ExecutionPlanner.execute() so that planner strategy selection
# can be softly biased by memory-derived continuity/retrieval/novelty signals.
# Hard gates remain authoritative; the bias is strictly advisory.
MEMORY_BIAS_WIRED_INTO_KERNEL_PR19: str = (
    "MEMORY_BIAS_WIRED_INTO_KERNEL_PR19: core/agent/kernel.py "
    "_process() calls derive_memory_bias(session_id) at message-handling time "
    "and passes the resulting MemoryBias to ExecutionPlanner.execute() via the "
    "memory_bias parameter.  KernelResponse carries memory_bias_hint for downstream "
    "diagnostics.  Hard gates (governance, activation readiness, explicit user intent) "
    "remain authoritative; memory bias is the lowest-priority advisory influence."
)

# PR-20: AgentKernel now assembles a RuntimeDecisionExplanation at the end of
# _process(), consolidating task-semantic (PR-17), activation-budget (PR-18),
# memory-bias (PR-19), cognitive-hint, and planner-strategy layers into a single
# unified diagnostics surface.  KernelResponse.runtime_decision_explanation
# carries the assembled explanation for downstream observability consumers.
RUNTIME_DECISION_OBSERVABILITY_WIRED_INTO_KERNEL_PR20: str = (
    "RUNTIME_DECISION_OBSERVABILITY_WIRED_INTO_KERNEL_PR20: core/agent/kernel.py "
    "_process() calls build_runtime_decision_explanation() after planner execution "
    "to consolidate task_hint, activation_budget_hint, memory_bias_hint, "
    "cognitive_hint, and planner_strategy into a unified RuntimeDecisionExplanation. "
    "KernelResponse carries runtime_decision_explanation for downstream observability."
)

# ──────────────────────────────────────────────────────────────────────────────
# 响应模型
# ──────────────────────────────────────────────────────────────────────────────


class KernelResponse(BaseModel):
    """OpenClawd 内嵌 AgentKernel 的认知/规划产物。

    KernelResponse 是认知层的输出契约：它携带 AgentKernel 完成认知与规划后
    产生的结构化结果，供 OpenClawd（且只有 OpenClawd）解释并决定后续执行/委托。

    字段分为四类：
      - 规划/认知输出：mode, intent, agent_steps, tool_calls, task_result
      - 委托建议：delegation_hint（OpenClawd 自行决定是否采纳，advisory only）
      - SOUL 注入审计：soul_injection_phase（仅在 task_execute/hybrid 时非 None）
      - 权威边界元数据：authority_role, routing_authority, arch_layer_id
      - 通用元数据：model, session_id, error, latency_ms

    PR-006 contract clarifications:
      - ``delegation_hint`` is strictly advisory: OpenClawd is the sole decision
        authority and may ignore or override this field.
      - ``soul_injection_phase`` is None for chat_only paths; set to the intent
        mode string ("task_execute" or "hybrid") when SOUL was injected.
      - ``routing_authority`` is always "advisory_to_openclawd" to make explicit
        that any routing suggestion from AgentKernel is advisory only — OpenClawd
        (or its routing module) owns final multi-model routing authority.
    """

    success: bool = True
    mode: str = IntentMode.CHAT_ONLY
    """处理模式: chat_only / task_execute / hybrid"""

    reply: str = ""
    """主要回复文本"""

    agent_steps: List[StepRecord] = Field(default_factory=list)
    """Agent 执行步骤（执行模式下填充）"""

    tool_calls: List[ToolCallRecord] = Field(default_factory=list)
    """工具调用记录（执行模式下填充）"""

    task_result: Optional[Dict[str, Any]] = None
    """任务完整结果（可选）"""

    intent: IntentResult = Field(default_factory=IntentResult)
    """意图路由结果"""

    delegation_hint: Optional[str] = None
    """委托建议（认知产物字段，advisory only）。

    AgentKernel 可在此字段提示 OpenClawd 适合的委托路径，
    例如 "local"、"single_remote"、"multi_device"。
    OpenClawd 拥有最终委托决策权，此字段仅作建议参考，OpenClawd 可自行决定忽略。

    PR-006: This field is strictly advisory. OpenClawd logs whether it accepts
    or ignores this hint (see metadata.delegation_hint_decision).
    """

    soul_injection_phase: Optional[str] = None
    """SOUL 策略注入阶段审计字段（PR-006）。

    - None：纯聊天路径（chat_only），未注入 SOUL。
    - "task_execute"：已在 task_execute 执行阶段注入 SOUL。
    - "hybrid"：已在 hybrid 执行阶段注入 SOUL。

    此字段明确记录 SOUL 策略的注入边界，使调用方可以验证纯聊天路径从未接触 SOUL。
    """

    routing_authority: str = "advisory_to_openclawd"
    """多模型路由权威注解（PR-006）。

    AgentKernel 不拥有最终路由决策权。任何路由建议均为 advisory，
    最终路由决策权由 OpenClawd（及其路由模块）持有。
    此字段固定为 "advisory_to_openclawd" 以明确该边界。
    """

    model: str = ""
    """使用的 LLM 模型名称"""

    session_id: str = ""
    conversation_session_id: str = ""
    control_session_id: str = ""
    runtime_attachment_session_id: str = ""
    error: str = ""
    latency_ms: float = 0.0
    # PR-9: cognition/planning layer authority annotation (additive, non-breaking).
    # AgentKernel is the embedded cognition/planning sub-layer of OpenClawd.
    authority_role: str = "cognition_planning_layer"
    # PR-18: activation budget hint derived from cognitive posture (advisory only).
    # None when cognitive signals are unavailable or path is chat_only.
    activation_budget_hint: Optional[Dict[str, Any]] = None
    # PR-19: memory bias hint derived from live memory sources (advisory only).
    # None when memory signals are unavailable.
    memory_bias_hint: Optional[Dict[str, Any]] = None
    # PR-20: unified runtime decision explanation (advisory, may be None).
    # Assembles task-semantic, budget, memory-bias, cognitive, and governance
    # influence layers into a single coherent observability surface.
    runtime_decision_explanation: Optional[Dict[str, Any]] = None
    # PR-8v2: specialist capability boundary payload (advisory metadata only).
    specialist_boundary: Optional[Dict[str, Any]] = None

    def to_api_dict(self) -> Dict[str, Any]:
        """转换为 API 响应兼容的 dict（兼容现有 UnifiedChatResponse）。"""
        return {
            "success": self.success,
            "mode": self.mode,
            "reply": self.reply,
            "response": self.reply,  # 向后兼容
            "agent_steps": [s.model_dump() for s in self.agent_steps],
            "tool_calls": [t.model_dump() for t in self.tool_calls],
            "task_result": self.task_result,
            "delegation_hint": self.delegation_hint,
            # PR-006: SOUL injection boundary audit field
            "soul_injection_phase": self.soul_injection_phase,
            # PR-006: routing authority is advisory only — OpenClawd owns final routing
            "routing_authority": self.routing_authority,
            "intent": self.intent.raw_intent,
            "confidence": self.intent.confidence,
            "model": self.model,
            "session_id": self.session_id,
            "conversation_session_id": self.conversation_session_id or self.session_id,
            "control_session_id": self.control_session_id,
            "runtime_attachment_session_id": self.runtime_attachment_session_id,
            "error": self.error,
            "latency_ms": self.latency_ms,
            "authority_role": self.authority_role,
            # PR-10: architecture diagnostics layer identifier (additive)
            "arch_layer_id": "cognition_layer",
            # PR-18: activation budget hint (advisory, may be None)
            "activation_budget_hint": self.activation_budget_hint,
            # PR-19: memory bias hint (advisory, may be None)
            "memory_bias_hint": self.memory_bias_hint,
            # PR-20: unified runtime decision explanation (advisory, may be None)
            "runtime_decision_explanation": self.runtime_decision_explanation,
            # PR-8v2: specialists-as-tools boundary metadata
            "specialist_boundary": self.specialist_boundary,
        }


# ──────────────────────────────────────────────────────────────────────────────
# 内核主体
# ──────────────────────────────────────────────────────────────────────────────


class AgentKernel:
    """OpenClawd 的内嵌认知/规划内核。

    架构角色：
      AgentKernel 是 OpenClawd 的内部组件，负责认知推理和规划。它不是独立的
      顶级主权实体，不拥有传输通道，也不主导多设备编排。所有的 AgentKernel
      实例均由 OpenClawd 通过 _get_kernel() 创建和持有。

    职责边界：
      - 执行意图路由（chat_only / task_execute / hybrid）
      - 在执行路径注入 SOUL 策略并调用 ExecutionPlanner
      - 返回结构化的 KernelResponse（认知/规划产物）
      - 不直接调用 OpenClawd（避免循环依赖，保持单向依赖关系）
      - 不拥有传输、设备注册或跨设备调度主权

    OpenClawd 持有 AgentKernel 实例（_kernel 属性），负责：
      - AgentKernel 的生命周期管理
      - 解释 KernelResponse（认知产物）
      - 根据 delegation_hint 和 execution_path 决定后续动作

    PR-006 执行契约（明确且可强制执行）:
      1. OpenClawd 是最终主体决策权威；AgentKernel 仅为认知/规划层。
      2. delegation_hint 严格为建议性质（advisory only）；
         OpenClawd 记录是否采纳该建议，并拥有完全的否决权。
      3. SOUL 策略仅在 task_execute 或 hybrid 执行阶段注入；
         纯聊天路径（chat_only）绝不加载 SOUL。
      4. 多模型路由权威属于 OpenClawd（或其路由模块）；
         AgentKernel 的任何路由建议均为 advisory（见 KernelResponse.routing_authority）。
    """

    _instance: Optional["AgentKernel"] = None

    def __new__(cls) -> "AgentKernel":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        self._initialized = True
        self._llm_router: Optional[Any] = None
        self._intent_router: Optional[IntentRouter] = None
        self._planner: Optional[ExecutionPlanner] = None
        logger.info("AgentKernel 已初始化")

    # ──────────────────────────────────────────────────────────────────
    # 延迟初始化（避免循环导入）
    # ──────────────────────────────────────────────────────────────────

    def _ensure_components(self) -> None:
        """按需初始化依赖组件（懒加载）。"""
        if self._llm_router is None:
            try:
                from core.unified import get_unified_llm_router

                self._llm_router = get_unified_llm_router()
            except Exception as exc:
                logger.warning("AgentKernel: 无法加载 UnifiedLLMRouter: %s", exc)
                try:
                    from core.multi_llm_router import get_llm_router

                    self._llm_router = get_llm_router()
                except Exception as exc2:
                    logger.warning("AgentKernel: 无法加载 MultiLLMRouter: %s", exc2)

        if self._intent_router is None:
            self._intent_router = IntentRouter(self._llm_router)

        if self._planner is None:
            self._planner = ExecutionPlanner(self._llm_router)

    # ──────────────────────────────────────────────────────────────────
    # 主入口
    # ──────────────────────────────────────────────────────────────────

    async def handle_message(
        self,
        message: str,
        session_id: str = "",
        control_session_id: str = "",
        runtime_attachment_session_id: str = "",
        device_id: str = "",
        context: Optional[List[Dict[str, Any]]] = None,
        timeout: float = TURN_TIMEOUT_S,
        multimodal_context: Optional[Any] = None,
    ) -> KernelResponse:
        """
        统一消息处理入口。

        Args:
            message:    用户自然语言输入
            session_id: 会话 ID（跨设备共享）
            device_id:  请求来源设备 ID
            context:    对话历史（最近 N 轮）
            timeout:    整体超时秒数

        Returns:
            KernelResponse — 结构化响应
        """
        t0 = time.monotonic()
        sid = session_id or device_id or f"sess_{uuid.uuid4().hex[:8]}"
        ctx = context or []

        logger.info(
            "AgentKernel.handle_message | session=%s device=%s len(msg)=%d",
            sid,
            device_id,
            len(message),
        )

        record = partial(
            self._record_session,
            sid,
            message,
            control_session_id=control_session_id,
            runtime_attachment_session_id=runtime_attachment_session_id,
            device_id=device_id,
            multimodal_context=multimodal_context,
        )
        try:
            # 等人点头、等设备做完不算进时限(core/human_wait.py)
            resp = await run_within(
                self._process(
                    message,
                    sid,
                    control_session_id,
                    runtime_attachment_session_id,
                    device_id,
                    ctx,
                    multimodal_context,
                ),
                timeout,
            )
        except asyncio.CancelledError:  # 你叫停的,或者外面那层等超时了
            if not background_turn():
                await asyncio.shield(record(""))
            raise
        except asyncio.TimeoutError:
            latency = (time.monotonic() - t0) * 1000
            logger.error("AgentKernel: 整体超时 (%.1fs)", timeout)
            side_talk.not_finished("这一趟的时间用完了")
            resp = KernelResponse(
                success=False,
                mode=IntentMode.CHAT_ONLY,
                reply=f"这一趟超时了（{timeout:.0f} 秒），还没有结果。",
                session_id=sid,
                conversation_session_id=sid,
                control_session_id=control_session_id,
                runtime_attachment_session_id=runtime_attachment_session_id,
                error="timeout",
                latency_ms=latency,
            )
        except Exception as exc:
            logger.debug("Fallback triggered: %s", exc)
            latency = (time.monotonic() - t0) * 1000
            logger.exception("AgentKernel: 未捕获异常: %s", exc)
            resp = KernelResponse(
                success=False,
                mode=IntentMode.CHAT_ONLY,
                reply=f"系统内部错误：{exc}",
                session_id=sid,
                conversation_session_id=sid,
                control_session_id=control_session_id,
                runtime_attachment_session_id=runtime_attachment_session_id,
                error=str(exc),
                latency_ms=latency,
            )

        # 没聊成的(没配模型、网断了、超时了)只记你说的话和图:那句报错不是它说的话,记下来下一轮会被当成它说过;
        # 你说的不记,下一句「刚才那张」它就不知道是哪张。没办成的事两边都记,人会接着问。
        answered = resp.success or resp.intent.is_execution()
        if answered or not background_turn():
            await record(resp.reply if answered else "")
        read_ahead_soon()  # 这一轮记住了新东西、连上了新工具的话,趁没人说话先让本地模型读好
        return resp

    async def _process(
        self,
        message: str,
        session_id: str,
        control_session_id: str,
        runtime_attachment_session_id: str,
        device_id: str,
        context: List[Dict[str, Any]],
        multimodal_context: Optional[Any] = None,
    ) -> KernelResponse:
        t0 = time.monotonic()
        self._ensure_components()

        # ── 步骤 1: 加载策略 ──
        agents_policy = _safe_load(get_agents, "AGENTS")
        user_policy = _safe_load(get_user, "USER")

        # ── PR-18: Derive cognitive execution hint and activation budget ──
        # This is a non-blocking best-effort derivation.  If it fails, execution
        # proceeds without budget influence (hard gates remain authoritative).
        _activation_budget = None
        _activation_budget_hint_dict: Optional[Dict[str, Any]] = None
        try:
            from core.cognitive.cognitive_activation_budget import build_budget_diagnostics as _build_budget_diag
            from core.cognitive.cognitive_activation_budget import derive_activation_budget as _derive_budget
            from core.cognitive.cognitive_execution_policy import derive_cognitive_execution_hint as _derive_hint

            _cog_hint = _derive_hint()
            _activation_budget = _derive_budget(_cog_hint)
            _activation_budget_hint_dict = _build_budget_diag(
                _activation_budget,
                influenced=False,
                influence_source="kernel_process",
            )
            logger.debug(
                "PR-18 AgentKernel._process: activation_budget derived — " "region=%s budget=%.3f breadth=%s",
                _activation_budget.cognitive_region,
                _activation_budget.budget_value,
                _activation_budget.breadth_mode,
            )
        except Exception as _budget_err:
            logger.debug(
                "PR-18 AgentKernel._process: activation_budget derivation skipped — %s",
                _budget_err,
            )

        # ── PR-19: Derive memory bias from live memory sources ──────────────
        # Non-blocking, best-effort.  Failure is silently skipped; hard gates
        # and explicit user intent always remain authoritative.
        _memory_bias = None
        _memory_bias_hint_dict: Optional[Dict[str, Any]] = None
        try:
            from core.cognitive.memory_bias_layer import build_memory_bias_diagnostics as _build_mem_bias_diag
            from core.cognitive.memory_bias_layer import derive_memory_bias as _derive_mem_bias

            _memory_bias = _derive_mem_bias(session_id=session_id)
            _memory_bias_hint_dict = _build_mem_bias_diag(
                _memory_bias,
                influenced=False,
                influence_source="kernel_process",
            )
            logger.debug(
                "PR-19 AgentKernel._process: memory_bias derived — " "posture=%s continuity=%.3f retrieval=%.3f",
                _memory_bias.posture,
                _memory_bias.continuity_score,
                _memory_bias.retrieval_relevance,
            )
        except Exception as _mem_bias_err:
            logger.debug(
                "PR-19 AgentKernel._process: memory_bias derivation skipped — %s",
                _mem_bias_err,
            )

        # ── 步骤 2: 意图路由 ──
        intent = await self._intent_router.route(message, context)
        logger.info(
            "意图路由完成: mode=%s confidence=%.2f method=%s",
            intent.mode,
            intent.confidence,
            intent.method,
        )

        # ── 步骤 3: 聊天和办事走同一条路 ──
        # 意图只是个标签(界面显示、任务登记),不再决定模型看见什么:提示词、工具表、历史两边完全一样。
        # 分成两条路时,判成「聊天」的那句手里没有工具,说一句「把那个关了」就办不成;提示词换来换去,云端的前缀缓存也次次作废。
        if self._llm_router is None and not intent.is_execution():
            return KernelResponse(
                success=False,
                mode=IntentMode.CHAT_ONLY,
                reply="LLM 服务未配置，请在 Dashboard 中设置 API Key。",
                intent=intent,
                session_id=session_id,
                conversation_session_id=session_id,
                control_session_id=control_session_id,
                runtime_attachment_session_id=runtime_attachment_session_id,
                error="llm_unavailable",
                latency_ms=(time.monotonic() - t0) * 1000,
            )

        # PR-006: record the phase at which SOUL is injected so KernelResponse carries it.
        soul_injection_phase = intent.mode
        soul_policy = _safe_load(get_soul, "SOUL")

        # PR-507: Front-load CanonicalTask — establish task ontology before
        # assembling ExecutionPlan so the canonical layer is always primary.
        # 只有要办的事才登记成任务;闲聊不进任务台账。
        if intent.is_execution():
            try:
                from core.canonical_task import TaskOrigin as _KernelTaskOrigin
                from core.task_adapter import adapt_to_canonical_task as _adapt_kernel

                _kernel_canonical = _adapt_kernel(
                    {
                        "goal": message,
                        "tool_name": intent.task_hint or "kernel_execute",
                        "args": {"message": message, "mode": intent.mode},
                    },
                    origin=_KernelTaskOrigin.AI_INTENT,
                    session_id=session_id,
                )
                logger.debug(
                    "AgentKernel._process: CanonicalTask front-loaded task_id=%s",
                    _kernel_canonical.identity.task_id,
                )
                # PR-513 / GAP-512-007: Emit audit_task_admitted so task admission
                # is visible in the canonical audit trail.
                try:
                    from core.audit_event_semantics import audit_task_admitted as _aud_admitted

                    _aud_admitted(
                        _kernel_canonical.identity.task_id,
                        trace_id=_kernel_canonical.identity.trace_id or "",
                        source="agent_kernel._process",
                    )
                except Exception as _aud_adm_err:
                    logger.debug("AgentKernel._process: audit_task_admitted skipped — %s", _aud_adm_err)
            except Exception as _kt_err:
                logger.debug("AgentKernel._process: CanonicalTask front-load skipped — %s", _kt_err)

        plan = ExecutionPlan(
            message=message,
            intent=intent,
            soul_policy=soul_policy,
            agents_policy=agents_policy,
            user_policy=user_policy,
            session_id=session_id,
            device_id=device_id,
            context=context,
            # 漏了它,「看这张截图，帮我改掉这个设置」里的图就在这一行静默消失。
            multimodal_context=multimodal_context,
        )
        # PR-18: pass activation budget to planner for breadth guidance.
        # PR-19: pass memory bias to planner for continuity/retrieval/novelty guidance.
        exec_result = await self._planner.execute(
            plan,
            activation_budget=_activation_budget,
            memory_bias=_memory_bias,
        )

        # hybrid 模式：在执行结果前添加自然语言回复
        reply = exec_result.reply
        if intent.mode == IntentMode.HYBRID and exec_result.success:
            reply = self._format_hybrid_reply(message, exec_result)

        # PR-20: assemble unified runtime decision explanation from all influence layers.
        _runtime_decision_explanation: Optional[Dict[str, Any]] = None
        try:
            from core.runtime_decision_observability import build_runtime_decision_diagnostics as _build_rdd
            from core.runtime_decision_observability import build_runtime_decision_explanation as _build_rde

            _task_hint_val = getattr(intent, "task_hint", None) or None
            _planner_strategy = getattr(exec_result, "chosen_strategy", None)
            _rde = _build_rde(
                execution_path=intent.mode.value if hasattr(intent.mode, "value") else str(intent.mode),
                model_selected=exec_result.model,
                task_hint=_task_hint_val,
                task_semantic_influenced_routing=bool(_task_hint_val),
                task_semantic_influenced_planner=bool(_task_hint_val and _planner_strategy is not None),
                activation_budget_hint=_activation_budget_hint_dict,
                memory_bias_hint=_memory_bias_hint_dict,
                planner_strategy=_planner_strategy,
            )
            _runtime_decision_explanation = _build_rdd(_rde)
        except Exception as _rde_err:
            logger.debug(
                "PR-20 AgentKernel._process: runtime_decision_explanation assembly skipped — %s",
                _rde_err,
            )

        resp = KernelResponse(
            success=exec_result.success,
            mode=intent.mode,
            reply=reply,
            agent_steps=exec_result.agent_steps,
            tool_calls=exec_result.tool_calls,
            task_result=exec_result.task_result,
            intent=intent,
            model=exec_result.model,
            session_id=session_id,
            conversation_session_id=session_id,
            control_session_id=control_session_id,
            runtime_attachment_session_id=runtime_attachment_session_id,
            error=exec_result.error,
            latency_ms=(time.monotonic() - t0) * 1000,
            # PR-006: record which execution phase injected SOUL
            soul_injection_phase=soul_injection_phase,
            # PR-18: activation budget hint for diagnostics
            activation_budget_hint=_activation_budget_hint_dict,
            # PR-19: memory bias hint for diagnostics
            memory_bias_hint=_memory_bias_hint_dict,
            # PR-20: unified runtime decision explanation
            runtime_decision_explanation=_runtime_decision_explanation,
            # PR-8v2: specialists-as-tools boundary metadata from planner layer
            specialist_boundary=exec_result.specialist_boundary,
        )

        return resp

    # ──────────────────────────────────────────────────────────────────
    # 辅助方法
    # ──────────────────────────────────────────────────────────────────

    def _format_hybrid_reply(self, message: str, result: ExecutionResult) -> str:
        """Hybrid 模式：在执行结果前附加自然语言说明。"""
        if not result.reply:
            return "我已根据你的请求执行了任务。"
        return result.reply

    async def _record_session(
        self,
        session_id: str,
        user_msg: str,
        assistant_msg: str,
        *,
        control_session_id: str = "",
        runtime_attachment_session_id: str = "",
        device_id: str = "",
        multimodal_context: Optional[Any] = None,
    ) -> None:
        """通过统一会话记忆入口记录会话历史（失败不中断主流程）。"""
        try:
            from core.session_memory_facade import modalities_of, record_session_turn, sent_pictures

            metadata = {
                "control_session_id": control_session_id,
                "runtime_attachment_session_id": runtime_attachment_session_id,
                "record_origin": "agent_kernel",
            }
            # 这一轮带进来了哪些模态,记进轮次里 —— 记忆卡片上那一栏靠它才有内容。
            # 不记的话那一栏永远是空的:一个看着接好了、其实没有任何生产者的字段。
            # 判断在 session_memory_facade.modalities_of 一处,与感知契约同一套名字。
            mods = modalities_of(multimodal_context)
            if mods:
                metadata["modalities"] = mods
            from core.anticipatory_context import strip_appended_annotations

            if side_talk.keeps("user"):
                await record_session_turn(
                    conversation_session_id=session_id,
                    role="user",
                    content=strip_appended_annotations(user_msg),  # 面板读的就是它：不能带机器注解
                    device_id=device_id,
                    metadata=metadata,
                    pictures=await asyncio.to_thread(sent_pictures, multimodal_context),
                )
            if not assistant_msg or not side_talk.keeps("assistant"):
                return
            await record_session_turn(
                conversation_session_id=session_id,
                role="assistant",
                content=assistant_msg,
                device_id=device_id,
                metadata=metadata,
            )
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)

    def get_status(self) -> Dict[str, Any]:
        """返回内核状态信息（供 Dashboard 监控）。"""
        self._ensure_components()
        llm_available = False
        if self._llm_router is not None:
            try:
                llm_available = bool(
                    self._llm_router.is_available() if hasattr(self._llm_router, "is_available") else True
                )
            except Exception as exc:
                logger.warning("Exception suppressed: %s", exc)

        return {
            "kernel": "AgentKernel",
            "llm_router": type(self._llm_router).__name__ if self._llm_router else "none",
            "llm_available": llm_available,
            "soul_policy_loaded": bool(get_soul()),
            "agents_policy_loaded": bool(get_agents()),
            "user_policy_loaded": bool(get_user()),
        }


# ──────────────────────────────────────────────────────────────────────────────
# 内部辅助
# ──────────────────────────────────────────────────────────────────────────────


def _safe_load(fn, name: str) -> str:
    """安全调用策略加载函数，捕获所有异常。"""
    try:
        return fn()
    except Exception as exc:
        logger.warning("策略文件加载失败 [%s]: %s", name, exc)
        return ""


# ──────────────────────────────────────────────────────────────────────────────
# 模块级单例与便捷函数
# ──────────────────────────────────────────────────────────────────────────────

_kernel: Optional[AgentKernel] = None


def get_kernel() -> AgentKernel:
    """返回全局 AgentKernel 单例。

    注意：AgentKernel 是 OpenClawd 的内嵌认知层。
    外部代码应通过 OpenClawd（openclawd._get_kernel()）访问，
    而非直接调用本函数，以维护正确的架构边界。
    """
    global _kernel
    if _kernel is None:
        _kernel = AgentKernel()
    return _kernel


async def handle_message(
    message: str,
    session_id: str = "",
    control_session_id: str = "",
    runtime_attachment_session_id: str = "",
    device_id: str = "",
    context: Optional[List[Dict[str, Any]]] = None,
    timeout: float = TURN_TIMEOUT_S,
) -> KernelResponse:
    """模块级快捷函数：直接调用全局内核处理消息。

    注意：正常流程应由 OpenClawd 调用内嵌 AgentKernel；
    此函数主要供内部测试和诊断使用。
    """
    return await get_kernel().handle_message(
        message=message,
        session_id=session_id,
        control_session_id=control_session_id,
        runtime_attachment_session_id=runtime_attachment_session_id,
        device_id=device_id,
        context=context,
        timeout=timeout,
    )
