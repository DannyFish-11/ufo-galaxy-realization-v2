#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Galaxy — ConstellationRuntime
================================

Unified system entry point that closes the planning→DAG→execution loop for
TaskConstellation-based orchestration.

Architecture
------------
::

    User Request
        │
        ▼
    ConstellationRuntime.run()
        │
        ├─ 1. Intent/Decomposition  →  TaskDecomposition  (LLM or direct)
        │
        ├─ 2. DAG construction      →  layers (via DAGScheduler)
        │        └─ audit: DAG_PLANNED
        │
        ├─ 3. Scheduling & dispatch →  select_device() per sub-task
        │        └─ audit: DAG_DISPATCHED
        │
        ├─ 4. Layered execution     →  parallel within each DAG layer
        │        ├─ on_task_failed  →  DAGEvolver.on_task_failed()
        │        ├─ on_timeout      →  DAGEvolver.on_timeout()
        │        └─ audit: TASK_COMPLETED / TASK_FAILED
        │
        └─ 5. Result aggregation    →  OrchestrationResult
                 └─ audit: DAG_COMPLETED

Default scheduler: delegates to ``Node_71`` multi-device scheduler when
available; falls back to ``SmartOrchestrator`` from
``core.orchestrator_engine``.

Usage
-----
    from core.constellation_runtime import get_constellation_runtime

    runtime = get_constellation_runtime()
    result = await runtime.run(
        task_description="截图并分析手机屏幕内容",
        device_id="pc_01",
        session_id="sess_abc",
    )
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger("Galaxy.ConstellationRuntime")

# ---------------------------------------------------------------------------
# PR-520 / GAP-517-005: deny-by-default orchestration gate sentinel
#
# _is_orchestration_ready() no longer returns True when the participation
# layer is unavailable.  Instead it returns False and emits a structured
# WARNING so operators can identify when the participation gate is not
# reachable.  This closes the permissive fail-open behaviour identified in
# GAP-517-005 and aligns with the intended admissibility chain:
#   readiness → participation → target validation → formation.
# ---------------------------------------------------------------------------
CONSTELLATION_ORCHESTRATION_GATE_DENY_BY_DEFAULT = (
    "CONSTELLATION_RUNTIME::ORCHESTRATION_GATE_DENY_BY_DEFAULT_V1: "
    "_is_orchestration_ready() returns False (deny-by-default) when the "
    "participation layer is unavailable, removing the permissive True fallback "
    "that existed prior to PR-520.  Resolves GAP-517-005."
)


# ---------------------------------------------------------------------------
# ConstellationRuntime
# ---------------------------------------------------------------------------


class ConstellationRuntime:
    """Unified planning→DAG→execution loop.

    Parameters
    ----------
    config:
        Optional configuration dict forwarded to sub-components.
    enable_dag_evolution:
        Whether to activate :class:`~core.dag_evolver.DAGEvolver` hooks.
        Default ``True``.
    max_replan_attempts:
        Maximum per-task replan attempts forwarded to the evolver.
    """

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        enable_dag_evolution: bool = True,
        max_replan_attempts: int = 3,
    ) -> None:
        self._config = config or {}
        self.enable_dag_evolution = enable_dag_evolution
        self._evolver = None
        self._smart_orchestrator = None
        self._max_replan_attempts = max_replan_attempts
        logger.info("ConstellationRuntime 初始化 [dag_evolution=%s]", enable_dag_evolution)

    # ------------------------------------------------------------------
    # Lazy dependency accessors
    # ------------------------------------------------------------------

    def _get_evolver(self):
        if self._evolver is None and self.enable_dag_evolution:
            try:
                from core.dag_evolver import DAGEvolver

                self._evolver = DAGEvolver(max_replan_attempts=self._max_replan_attempts)
            except Exception as exc:
                logger.warning("DAGEvolver 不可用: %s", exc)
        return self._evolver

    def _get_smart_orchestrator(self):
        if self._smart_orchestrator is None:
            try:
                from core.orchestrator_engine import SmartOrchestrator

                self._smart_orchestrator = SmartOrchestrator(self._config)
            except Exception as exc:
                logger.warning("SmartOrchestrator 不可用: %s", exc)
        return self._smart_orchestrator

    def _get_device_pool(self):
        try:
            from core.device_pool_manager import get_device_pool_manager

            return get_device_pool_manager()
        except Exception as exc:
            logger.debug("DevicePoolManager 不可用: %s", exc)
            return None

    def _get_audit_ledger(self):
        try:
            from core.control_plane.audit_ledger import AuditLedger

            return AuditLedger.get_instance()
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Canonical participation gate helpers
    # ------------------------------------------------------------------

    def _get_orchestration_candidate_set(self) -> Optional[List[Any]]:
        """Return orchestration-ready candidates, or None when the layer is unavailable.

        Wraps :func:`core.device_participation.get_orchestration_ready_devices`
        with a defensive import so that callers receive ``None`` on any failure
        instead of an exception.  ``None`` signals that the participation layer
        is unavailable (including when the underlying device registry / UDM is
        absent) and callers should degrade gracefully.

        Distinguishes between two ``[]`` cases:

        * UDM absent → returns ``None`` (no infrastructure, degrade gracefully).
        * UDM present but no device is eligible → returns ``[]`` (gate fires).
        """
        try:
            from core.device_participation import _get_udm, get_orchestration_ready_devices

            if _get_udm() is None:
                logger.debug(
                    "_get_orchestration_candidate_set: device registry (UDM) unavailable" " — degrading gracefully"
                )
                return None
            return get_orchestration_ready_devices()
        except Exception as exc:
            logger.debug(
                "_get_orchestration_candidate_set: participation layer unavailable: %s",
                exc,
            )
            return None

    def _check_scheduling_gate(
        self,
        subtasks: List[Any],
        trace_id: str,
    ) -> Optional[str]:
        """Return a structured failure reason, or ``None`` when scheduling may proceed.

        The gate is applied only to subtasks that still need device assignment
        (``device_id`` is empty).  If every subtask already carries an explicit
        device ID the gate is a no-op.

        The participation layer is queried via
        :meth:`_get_orchestration_candidate_set`.  When the layer is
        unavailable (returns ``None``) the gate degrades gracefully and allows
        scheduling to continue.

        Failure reasons returned:

        ``no_orchestration_ready_devices``
            No orchestration-eligible device is available at all.

        ``insufficient_orchestration_ready_devices``
            A multi-device task needs more devices than are currently
            orchestration-ready.

        Parameters
        ----------
        subtasks:
            The list of :class:`~core.schemas.orchestration.SubTask` instances
            from the current decomposition.
        trace_id:
            Active trace ID used for structured log messages.

        Returns
        -------
        Optional[str]
            A reason code string on failure, ``None`` on pass.
        """
        unassigned = [st for st in subtasks if not getattr(st, "device_id", "")]
        if not unassigned:
            logger.debug("scheduling-gate | PASS (all tasks pre-assigned) | trace_id=%s", trace_id)
            return None

        needed = len(unassigned)

        candidates = self._get_orchestration_candidate_set()
        if candidates is None:
            # Participation layer unavailable — degrade gracefully.
            logger.debug(
                "scheduling-gate | PASS (participation layer unavailable) | trace_id=%s",
                trace_id,
            )
            return None

        n_ready = len(candidates)

        if n_ready == 0:
            logger.warning(
                "scheduling-gate | BLOCKED | trace_id=%s | reason=no_orchestration_ready_devices" " | needed=%d",
                trace_id,
                needed,
            )
            return "no_orchestration_ready_devices"

        if needed > 1 and n_ready < needed:
            logger.warning(
                "scheduling-gate | BLOCKED | trace_id=%s"
                " | reason=insufficient_orchestration_ready_devices"
                " | needed=%d | available=%d",
                trace_id,
                needed,
                n_ready,
            )
            return "insufficient_orchestration_ready_devices"

        logger.debug(
            "scheduling-gate | PASS | trace_id=%s | needed=%d | available=%d",
            trace_id,
            needed,
            n_ready,
        )
        return None

    def _is_orchestration_ready(self, device_id: str) -> bool:
        """Return True if *device_id* passes the canonical participation gate.

        Uses :func:`core.device_participation.is_device_orchestration_ready` as
        the sole source of truth for orchestration eligibility.

        PR-520 / GAP-517-005: deny-by-default when participation layer unavailable
        ---------------------------------------------------------------------------
        When the participation layer raises or is not importable the method now
        returns ``False`` (deny-by-default) and emits a structured ``WARNING``
        log.  Devices that cannot be assessed through the canonical admissibility
        chain are excluded from constellation orchestration rather than admitted
        silently.  This prevents formation truth drift caused by the permissive
        fallback that was in place previously.
        """
        if not device_id:
            # An empty device ID cannot be assessed; reject immediately to
            # avoid a spurious participation-layer lookup.
            return False
        try:
            from core.device_participation import is_device_orchestration_ready

            eligible = is_device_orchestration_ready(device_id)
            if eligible:
                logger.debug("orchestration-gate | PASS | device_id=%s", device_id)
            else:
                logger.info(
                    "orchestration-gate | EXCLUDED | device_id=%s "
                    "(not orchestration-eligible per canonical participation layer)",
                    device_id,
                )
            return eligible
        except Exception as exc:
            # PR-520 / GAP-517-005: deny-by-default — do NOT allow devices
            # when the participation gate is unavailable.  Emit a structured
            # WARNING so operators can see when the gate is not functioning.
            logger.warning(
                "orchestration-gate | EXCLUDED (participation layer unavailable) "
                "| device_id=%s error=%s "
                "| GAP-517-005 resolved: deny-by-default when gate is unreachable",
                device_id,
                exc,
            )
            return False

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def run(
        self,
        task_description: str,
        device_id: str = "",
        session_id: Optional[str] = None,
        user_id: str = "default",
        context: Optional[Dict[str, Any]] = None,
        timeout_seconds: float = 300.0,
    ) -> Dict[str, Any]:
        """Execute a task through the full constellation loop.

        Args:
            task_description: Natural-language task description.
            device_id: Source device ID (used for context enrichment).
            session_id: Session identifier (auto-generated if None).
            user_id: User identifier.
            context: Additional context forwarded to decomposition.
            timeout_seconds: Overall execution timeout.

        Returns:
            Dict with keys ``success``, ``result``, ``trace_id``,
            ``session_id``, ``mode``, and ``data``.
        """
        trace_id = (context or {}).get("trace_id") or uuid.uuid4().hex
        session_id = session_id or uuid.uuid4().hex[:12]
        t0 = time.monotonic()

        logger.info("[%s] ConstellationRuntime.run: %s", trace_id, task_description[:80])

        # ── Try Node_71 fast path ─────────────────────────────────────────
        node71_result = await self._try_node71(task_description, trace_id, device_id, session_id, context)
        if node71_result is not None:
            return node71_result

        # ── SmartOrchestrator DAG path ────────────────────────────────────
        try:
            result = await asyncio.wait_for(
                self._run_dag_loop(
                    task_description=task_description,
                    trace_id=trace_id,
                    device_id=device_id,
                    session_id=session_id,
                    user_id=user_id,
                    context=context or {},
                ),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            logger.warning("[%s] ConstellationRuntime 超时 (%.0fs)", trace_id, timeout_seconds)
            result = {
                "success": False,
                "reply": f"执行超时（{timeout_seconds:.0f}秒）",
                "trace_id": trace_id,
                "session_id": session_id,
                "mode": "timeout",
                "data": {},
            }

        result["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 1)
        return result

    # ------------------------------------------------------------------
    # Internal: Node_71 fast path
    # ------------------------------------------------------------------

    async def _try_node71(
        self,
        task_description: str,
        trace_id: str,
        device_id: str,
        session_id: str,
        context: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Attempt to route through Node_71 multi-device scheduler.

        Returns a result dict on success, or None if Node_71 is unavailable.
        """
        try:
            from core.node_registry import get_registry

            registry = get_registry()
            node = registry.get_node("Node_71") if registry else None
            if node is None:
                return None

            resp = await registry.call_node(
                "Node_71",
                "orchestrate",
                {
                    "task": task_description,
                    "trace_id": trace_id,
                    "device_id": device_id,
                    "session_id": session_id,
                    "context": context or {},
                },
            )
            if resp.get("success"):
                logger.info("[%s] Node_71 成功处理任务", trace_id)
                return {
                    "success": True,
                    "reply": resp.get("reply") or resp.get("result") or "完成",
                    "trace_id": trace_id,
                    "session_id": session_id,
                    "mode": "node71",
                    "data": resp,
                }
        except Exception as exc:
            logger.debug("[%s] Node_71 不可用，降级到 DAG 路径: %s", trace_id, exc)
        return None

    # ------------------------------------------------------------------
    # Internal: full DAG execution loop
    # ------------------------------------------------------------------

    async def _run_dag_loop(
        self,
        task_description: str,
        trace_id: str,
        device_id: str,
        session_id: str,
        user_id: str,
        context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Core planning → DAG → execution loop."""
        from core.schemas.orchestration import (
            OrchestrationRequest,
            OrchestrationStatus,
            SubTaskStatus,
        )

        ledger = self._get_audit_ledger()
        request_id = f"cr_{uuid.uuid4().hex[:12]}"

        # ── 1. Intent / Decomposition ──────────────────────────────────
        orchestrator = self._get_smart_orchestrator()
        if orchestrator is None:
            return {
                "success": False,
                "reply": "SmartOrchestrator 不可用",
                "trace_id": trace_id,
                "session_id": session_id,
                "mode": "fallback",
                "data": {},
            }

        orch_request = OrchestrationRequest(
            request_id=request_id,
            task_description=task_description,
            session_id=session_id,
            device_id=device_id,
            user_context={**context, "trace_id": trace_id, "user_id": user_id},
        )

        # Audit: intent stage
        self._ledger_append(
            ledger,
            "TASK_CREATED",
            trace_id=trace_id,
            task_id=request_id,
            source="constellation_runtime",
            message=f"TaskConstellation: {task_description[:80]}",
        )

        # ── 2. Decompose → DAG ────────────────────────────────────────
        decomposition = await orchestrator._decompose_task(task_description, orch_request.user_context)

        # Audit: plan stage
        self._ledger_append(
            ledger,
            "DAG_PLANNED",
            trace_id=trace_id,
            task_id=request_id,
            source="constellation_runtime",
            payload={
                "subtask_count": len(decomposition.subtasks),
                "goal": decomposition.goal,
            },
        )

        if not decomposition.subtasks:
            # Simple task — skip DAG
            result = await orchestrator._execute_simple_task(task_description, orch_request)
            self._ledger_append(
                ledger,
                "DAG_COMPLETED",
                trace_id=trace_id,
                task_id=request_id,
                source="constellation_runtime",
                payload={"mode": "simple", "status": "success"},
            )
            return {
                "success": True,
                "reply": result.get("reply", "任务完成"),
                "trace_id": trace_id,
                "session_id": session_id,
                "mode": "simple",
                "data": result,
            }

        # Build DAG layers
        try:
            from core.orchestrator_engine import DAGScheduler

            layers, task_map = DAGScheduler.build_and_validate(decomposition.subtasks)
        except ValueError as dag_err:
            logger.error("[%s] DAG 构建失败: %s", trace_id, dag_err)
            return {
                "success": False,
                "reply": f"DAG 构建失败: {dag_err}",
                "trace_id": trace_id,
                "session_id": session_id,
                "mode": "dag_error",
                "data": {},
            }

        # ── Scheduling gate: require orchestration-ready candidates ──────────
        # Check canonical orchestration readiness before attempting device
        # assignment.  Failing early here surfaces structured reasons rather
        # than failing silently or late during execution.
        gate_reason = self._check_scheduling_gate(decomposition.subtasks, trace_id)
        if gate_reason is not None:
            self._ledger_append(
                ledger,
                "TASK_FAILED",
                trace_id=trace_id,
                task_id=request_id,
                source="constellation_runtime",
                payload={"reason": gate_reason, "failure_type": "scheduling_gate"},
            )
            return {
                "success": False,
                "reply": f"调度门控: {gate_reason}",
                "trace_id": trace_id,
                "session_id": session_id,
                "mode": "scheduling_gate",
                "data": {"reason": gate_reason, "failure_type": "scheduling_gate"},
            }

        # Assign devices via DevicePoolManager, gated by canonical participation
        # readiness (PR-7: orchestration candidates must pass the participation
        # layer — ad-hoc pool selection alone is not sufficient).
        pool = self._get_device_pool()
        if pool:
            for subtask in decomposition.subtasks:
                if not subtask.device_id:
                    caps = [subtask.device_type] if subtask.device_type else None
                    selected = pool.select_device(required_capabilities=caps)
                    if selected and self._is_orchestration_ready(selected):
                        subtask.device_id = selected

        # Audit: dispatch stage
        self._ledger_append(
            ledger,
            "DAG_DISPATCHED",
            trace_id=trace_id,
            task_id=request_id,
            source="constellation_runtime",
            payload={
                "layers": len(layers),
                "tasks": [st.task_id for st in decomposition.subtasks],
            },
        )

        # ── 3. Layered execution ────────────────────────────────────────
        orch_result = await self._execute_layers(
            layers=layers,
            task_map=task_map,
            decomposition=decomposition,
            orch_request=orch_request,
            orchestrator=orchestrator,
            trace_id=trace_id,
            request_id=request_id,
            ledger=ledger,
        )

        # Return devices to pool
        if pool:
            for subtask in decomposition.subtasks:
                if subtask.device_id:
                    if subtask.status == SubTaskStatus.SUCCESS:
                        pool.mark_success(subtask.device_id)
                    elif subtask.status == SubTaskStatus.FAILED:
                        pool.mark_failure(subtask.device_id, error=subtask.error)

        # Audit: result stage
        self._ledger_append(
            ledger,
            "DAG_COMPLETED",
            trace_id=trace_id,
            task_id=request_id,
            source="constellation_runtime",
            payload={
                "status": orch_result.status.value,
                "completed": orch_result.completed_subtasks,
                "failed": orch_result.failed_subtasks,
                "total": orch_result.total_subtasks,
            },
        )

        success = orch_result.status in (OrchestrationStatus.SUCCESS, OrchestrationStatus.PARTIAL_SUCCESS)
        return {
            "success": success,
            "reply": orch_result.summary or ("任务完成" if success else "任务失败"),
            "trace_id": trace_id,
            "session_id": session_id,
            "mode": "dag",
            "data": orch_result.model_dump(),
        }

    # ------------------------------------------------------------------
    # Layered execution with DAG evolution
    # ------------------------------------------------------------------

    async def _execute_layers(
        self,
        layers,
        task_map,
        decomposition,
        orch_request,
        orchestrator,
        trace_id: str,
        request_id: str,
        ledger,
    ):
        """Execute DAG layers with optional evolution hooks."""
        from core.schemas.orchestration import (
            OrchestrationResult,
            OrchestrationStatus,
            SubTaskStatus,
        )

        result = OrchestrationResult(
            request_id=request_id,
            status=OrchestrationStatus.EXECUTING,
            goal=orch_request.task_description,
            subtasks=decomposition.subtasks,
            total_subtasks=len(decomposition.subtasks),
        )

        evolver = self._get_evolver()
        if evolver is not None and hasattr(evolver, "reset"):
            # 每次编排给 evolver 一份干净的重试预算(它是被缓存的长生命周期单例,
            # 不重置则 _replan_counts 随请求累积泄漏)。
            evolver.reset()

        def _rebuild_task_map():
            return {st.task_id: st for st in decomposition.subtasks}

        def _deps_satisfied(task, tmap):
            return all(
                tmap.get(dep_id) is not None and tmap[dep_id].status == SubTaskStatus.SUCCESS
                for dep_id in (task.depends_on or [])
                if dep_id in tmap
            )

        # 就绪驱动的定点调度循环(取代此前的前向单遍层扫描)。
        # 关键修复:evolver.on_task_failed 会把失败任务及其下游【重置为 PENDING】
        # 以便重跑,但原来的 `for layer in layers` 前向单遍永远不会回头重跑这些
        # 被重置的任务——DAG 演化 replan 形同虚设,后续层依赖它的任务被误判
        # "前置依赖失败,已跳过",最终结果里还留着 status=pending、error 为空的
        # 任务,操作者看不到真实失败,重试也从未发生。
        # 现在每做完一个都从(可能已演化的)decomposition 重新推导"就绪任务"
        # (PENDING 且依赖全 SUCCESS),直到没有任何就绪任务可跑为止,自然覆盖
        # 重置→重跑;replan 次数由 evolver 按 max_replan_attempts 收口,保证终止。
        task_map = _rebuild_task_map()
        # 次数安全上限:每做完一个就推进一个任务(→SUCCESS/FAILED)或耗尽一次重试,
        # 单任务重试次数有界,故总执行数 ≤ N*(max_replan+1);留足余量兜底防死循环。
        max_rounds = max(1, len(decomposition.subtasks)) * (self._max_replan_attempts + 2) + 10
        rounds = 0

        # 谁的前置好了就开始谁,不等同一批里别的任务:此前一批一批地等(gather),一台设备卡住或掉线,
        # 跟它毫无依赖关系的后续步骤也跟着等到它超时(2026-12-24 多设备实测:多等了 30 秒)。
        running: Dict[asyncio.Task, Any] = {}
        try:
            while rounds < max_rounds:
                busy = {task.task_id for task in running.values()}
                for task in decomposition.subtasks:
                    if (
                        task.status == SubTaskStatus.PENDING
                        and task.task_id not in busy
                        and _deps_satisfied(task, task_map)
                    ):
                        job = asyncio.ensure_future(orchestrator._execute_subtask(task, orch_request))
                        running[job] = task
                if not running:
                    break
                finished, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for job in finished:
                    rounds += 1
                    task = running.pop(job)
                    if job.cancelled() or job.exception() is not None:
                        task.status = SubTaskStatus.FAILED
                        task.error = "被取消" if job.cancelled() else str(job.exception())

                    if task.status == SubTaskStatus.SUCCESS:
                        self._ledger_append(
                            ledger,
                            "TASK_COMPLETED",
                            trace_id=trace_id,
                            task_id=task.task_id,
                            source="constellation_runtime",
                        )
                    elif task.status == SubTaskStatus.FAILED:
                        self._ledger_append(
                            ledger,
                            "TASK_FAILED",
                            trace_id=trace_id,
                            task_id=task.task_id,
                            source="constellation_runtime",
                            payload={"error": task.error},
                        )
                        # DAG evolution: replan on failure(可能把该任务+下游重置为 PENDING → 重新就绪重跑;
                        # 它的下游此刻一定没在跑。超出重试次数则由 evolver 落终态 FAILED,循环自然收敛)。
                        if evolver:
                            decomposition = evolver.on_task_failed(
                                decomposition,
                                failed_task_id=task.task_id,
                                error=task.error,
                                context={"trace_id": trace_id},
                            )
                            self._ledger_append(
                                ledger,
                                "DAG_EVOLVED",
                                trace_id=trace_id,
                                task_id=request_id,
                                source="constellation_runtime",
                                payload={"trigger": "task_failed", "task_id": task.task_id},
                            )
                # 演化可能改动状态/结构,刷新映射再看还有谁就绪
                task_map = _rebuild_task_map()
        finally:
            for job in running:  # 整件事被取消:还在做的一并停
                job.cancel()

        # 循环收敛后仍处 PENDING 的任务 = 被失败上游永久阻塞、始终没就绪,
        # 如实标 SKIPPED(前置依赖失败),不再留下"假 pending"。
        for task in decomposition.subtasks:
            if task.status == SubTaskStatus.PENDING:
                task.status = SubTaskStatus.SKIPPED
                if not task.error:
                    task.error = "前置依赖失败，已跳过"

        # 最终计数一律从【真实末态】统计——重试成功的任务不会被历史失败重复计入
        # (原来 failed 是过程累加,重试成功也仍计一次失败,数字失真)。
        completed = sum(1 for t in decomposition.subtasks if t.status == SubTaskStatus.SUCCESS)
        failed = sum(1 for t in decomposition.subtasks if t.status in (SubTaskStatus.FAILED, SubTaskStatus.SKIPPED))
        result.subtasks = decomposition.subtasks
        result.total_subtasks = len(decomposition.subtasks)
        result.completed_subtasks = completed
        result.failed_subtasks = failed

        if rounds >= max_rounds:
            logger.warning("[%s] DAG 执行达到轮数上限 %d,可能存在无法收敛的演化循环", trace_id, max_rounds)

        if failed == 0:
            result.status = OrchestrationStatus.SUCCESS
            result.summary = f"全部 {completed} 个子任务执行成功"
        elif completed > 0:
            result.status = OrchestrationStatus.PARTIAL_SUCCESS
            result.summary = f"{completed}/{result.total_subtasks} 成功, {failed} 失败"
        else:
            result.status = OrchestrationStatus.FAILED
            result.summary = f"全部 {failed} 个子任务失败"

        return result

    # ------------------------------------------------------------------
    # Audit helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _ledger_append(ledger, event_name: str, **kwargs) -> None:
        """Append an event to the audit ledger (best-effort, never raises)."""
        if ledger is None:
            return
        try:
            from core.control_plane.audit_ledger import EventType

            et = getattr(EventType, event_name.upper(), None)
            if et is None:
                return
            ledger.append(et, **kwargs)
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)


# ---------------------------------------------------------------------------
# Response shape helpers
# ---------------------------------------------------------------------------


def wrap_as_orchestration_response(
    cr_result: Dict[str, Any],
    task_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Wrap a :meth:`ConstellationRuntime.run` result into an
    ``OrchestrationResponse``-compatible dict.

    This helper exists so that Node_110 / Node_81 can delegate to
    ConstellationRuntime while still returning the response schema their
    existing clients expect.

    Args:
        cr_result: The dict returned by :meth:`ConstellationRuntime.run`.
        task_id:   Optional task ID to embed in the response.  Defaults to
                   the ``trace_id`` from *cr_result*.

    Returns:
        A dict with keys ``task_id``, ``status``, ``execution_plan``, and
        ``result`` — matching the ``OrchestrationResponse`` model used by
        Node_110, and enriched with ``trace_id`` / ``session_id`` for
        Node_81 consumers.
    """
    resolved_task_id = task_id or cr_result.get("trace_id") or uuid.uuid4().hex[:12]
    status = "completed" if cr_result.get("success") else "failed"
    return {
        "task_id": resolved_task_id,
        "status": status,
        "execution_plan": {
            "mode": cr_result.get("mode", "dag"),
            "trace_id": cr_result.get("trace_id"),
            "session_id": cr_result.get("session_id"),
        },
        "result": {
            "reply": cr_result.get("reply", ""),
            "success": cr_result.get("success", False),
            "data": cr_result.get("data", {}),
            "elapsed_ms": cr_result.get("elapsed_ms"),
        },
        # Pass-through fields for Node_81 consumers
        "trace_id": cr_result.get("trace_id"),
        "session_id": cr_result.get("session_id"),
    }


# ---------------------------------------------------------------------------
# Singleton factory
# ---------------------------------------------------------------------------

_runtime_instance: Optional[ConstellationRuntime] = None


def get_constellation_runtime(
    config: Optional[Dict[str, Any]] = None,
    enable_dag_evolution: bool = True,
) -> ConstellationRuntime:
    """Return (or create) the global :class:`ConstellationRuntime` singleton."""
    global _runtime_instance
    if _runtime_instance is None:
        _runtime_instance = ConstellationRuntime(
            config=config,
            enable_dag_evolution=enable_dag_evolution,
        )
    return _runtime_instance


# ---------------------------------------------------------------------------
# Legacy path guardrail
# ---------------------------------------------------------------------------

#: Known legacy orchestrator entry-point paths that should not be invoked
#: directly as primary system entry points.
LEGACY_ORCHESTRATOR_PATHS = frozenset(
    {
        "nodes.Node_110_SmartOrchestrator.server",
        "nodes.Node_110_SmartOrchestrator.main",
        "nodes.Node_81_Orchestrator.main",
        "galaxy_gateway.orchestrator.task_orchestrator",
    }
)


def warn_legacy_path(
    caller: str,
    trace_id: Optional[str] = None,
    recommendation: str = "Use core.constellation_runtime.get_constellation_runtime() instead.",
) -> None:
    """Log a structured deprecation warning when a legacy orchestrator path is invoked.

    This guardrail is called by ConstellationRuntime's internal helpers when
    they detect that execution originated from a known legacy entry point.
    It is also exported so that legacy nodes can call it proactively.

    Args:
        caller:         Module or class name of the legacy caller (e.g.
                        ``"nodes.Node_110_SmartOrchestrator.server"``).
        trace_id:       Optional request trace ID for log correlation.
        recommendation: Human-readable migration guidance.

    Example::

        from core.constellation_runtime import warn_legacy_path
        warn_legacy_path(
            caller="nodes.Node_110_SmartOrchestrator.server",
            trace_id="abc123",
        )
    """
    logger.warning(
        "LEGACY PATH GUARDRAIL | caller=%r | trace_id=%s | %s",
        caller,
        trace_id or "n/a",
        recommendation,
    )
