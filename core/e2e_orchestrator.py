"""
Galaxy - 端到端编排器（便捷接口）
================================

**Architecture role: CONVENIENCE FACADE over the canonical execution chain**
------------------------------------------------------------------------------
``e2e_orchestrator`` is a **convenience facade** — it is NOT a parallel
top-level orchestration authority.  All actual execution passes through the
canonical chain::

    process_wake_event()          ← facade entry (this module)
        → DesktopPresenceRuntime  ← runtime shell
            → OpenClawd           ← subject/execution core (authority)
                → CommandRouter   ← canonical orchestration authority
                    → DeviceRouter ← canonical device dispatch authority

This module MUST NOT hold independent dispatch authority or bypass OpenClawd.
Any new orchestration feature should be added to OpenClawd / CommandRouter,
with this facade simply delegating to those components.

E2E_ORCHESTRATOR_ROLE sentinel: "convenience_facade"

唤醒事件经 :func:`process_wake_event` 进来，委托给 DesktopPresenceRuntime（控制面）。
对话与任务的入口在 ``core/routes/chat.py`` 等路由，同样直接进 DesktopPresenceRuntime。

PR-5 DAG 集成
-------------
当 ``enable_task_dag=true``（config.json）时，该模块同时暴露
:func:`compile_and_run_dag` 便捷入口，将高级计划编译成
:class:`~core.task_graph.TaskGraph` 并并行执行。
若 DAG 编译失败，会自动回退到现有线性执行路径并记录警告。

"""

import logging
from typing import Any, Dict, List, Optional

from core import upper_ports

logger = logging.getLogger("Galaxy.E2EOrchestrator")

# ---------------------------------------------------------------------------
# Architecture role declaration
# ---------------------------------------------------------------------------

E2E_ORCHESTRATOR_ROLE: str = "convenience_facade"
"""Role sentinel: e2e_orchestrator is a convenience facade over the canonical
execution chain (OpenClawd → CommandRouter → DeviceRouter).  It MUST NOT act
as an independent orchestration authority."""


# ---------------------------------------------------------------------------
# PR-5: DAG execution helpers
# ---------------------------------------------------------------------------


def _is_dag_enabled() -> bool:
    """Return True when the task-DAG feature flag is on."""
    try:
        from core.unified_config import get_config

        cfg = get_config()
        if hasattr(cfg, "get"):
            return bool(cfg.get("enable_task_dag", True))
        return bool(getattr(cfg, "enable_task_dag", True))
    except Exception:
        return True  # default-on when config unavailable


async def compile_and_run_dag(
    subtasks: List[Any],
    *,
    trace_id: str = "",
    runtime_session_id: str = "",
    context: Optional[Dict[str, Any]] = None,
    continue_on_failure: bool = True,
) -> Dict[str, Any]:
    """Compile a list of subtask objects into a :class:`~core.task_graph.TaskGraph`
    and execute it with parallel scheduling.

    This is the PR-5 DAG execution path, called by orchestrators that already
    hold a decomposed subtask list.

    Args:
        subtasks:            List of objects with ``task_id``, ``name``,
                             ``description``, ``depends_on``, ``device_id``
                             attributes (compatible with
                             :class:`~core.schemas.orchestration.SubTask`).
        trace_id:            Trace identifier propagated into every node.
        runtime_session_id:  Session identifier propagated into every node.
        context:             Additional key-value context for handlers.
        continue_on_failure: When ``True`` (default), failed nodes skip their
                             dependents; independent branches keep running.

    Returns:
        Dict with keys ``success``, ``done``, ``failed``, ``skipped``,
        ``elapsed_ms``, ``graph_id``, ``trace_id``, ``node_statuses``.
    """
    from core.task_graph import RetryPolicy, compile_subtasks_to_graph

    # Read retry defaults from config
    max_retries = 1
    retry_delay = 1.0
    try:
        from core.unified_config import get_config

        cfg = get_config()
        _get = cfg.get if hasattr(cfg, "get") else lambda k, d: getattr(cfg, k, d)
        max_retries = int(_get("task_dag_default_max_retries", 1))
        retry_delay = float(_get("task_dag_retry_delay_seconds", 1.0))
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)

    policy = RetryPolicy(max_retries=max_retries, retry_delay_seconds=retry_delay)

    try:
        graph = compile_subtasks_to_graph(
            subtasks,
            trace_id=trace_id,
            runtime_session_id=runtime_session_id,
            default_retry_policy=policy,
        )
    except ValueError as exc:
        logger.warning(
            "compile_and_run_dag: DAG compilation failed (%s), " "caller should fall back to linear execution.",
            exc,
        )
        return {
            "success": False,
            "error": f"DAG compilation failed: {exc}",
            "graph_id": "",
            "trace_id": trace_id,
            "done": 0,
            "failed": 0,
            "skipped": 0,
            "elapsed_ms": 0.0,
            "node_statuses": {},
        }

    result = await graph.execute(
        context=context or {},
        continue_on_failure=continue_on_failure,
    )
    outcome = {
        "success": result.success,
        "graph_id": result.graph_id,
        "trace_id": result.trace_id,
        "done": result.done_nodes,
        "failed": result.failed_nodes,
        "skipped": result.skipped_nodes,
        "elapsed_ms": result.elapsed_ms,
        "node_statuses": result.node_statuses,
        "error": result.error,
    }
    # 跑完的 DAG 各节点投到任务图（此前 DAG 路径的子任务在任务图里一个都看不见）
    try:
        from core.task_graph_runtime import WorkflowContributorKind, get_task_graph_runtime, project_workflow_to_graph

        project_workflow_to_graph(
            {
                **outcome,
                "session_id": runtime_session_id,
                "contributor": WorkflowContributorKind.E2E_ORCHESTRATOR.value,
            },
            get_task_graph_runtime(),
        )
    except Exception as exc:  # noqa: BLE001 — 投影失败不影响执行结果
        logger.debug("compile_and_run_dag: task graph projection skipped: %s", exc)
    return outcome


# ---------------------------------------------------------------------------
# PR-2: Multi-device execution entry point — always routes through TaskGraph
# ---------------------------------------------------------------------------


async def process_wake_event(
    device_id: str,
    wake_word: str,
    task_type: str = "general",
    extra: Optional[Dict] = None,
) -> Dict[str, Any]:
    """
    处理唤醒事件 — 创建会话并准备接收用户输入。

    Args:
        device_id: 唤醒来源设备
        wake_word: 唤醒词
        task_type: 任务类型 (voice/visual/general)
        extra: 附加数据

    Returns:
        {"session_id": str, "status": str}
    """
    try:
        session_roaming = upper_ports.resolve("gateway.session_roaming.session_roaming")

        session = session_roaming.create_session(
            device_id=device_id,
            wake_word=wake_word,
            meta={"task_type": task_type, **(extra or {})},
        )
        logger.info(f"唤醒事件已处理: device={device_id} wake_word={wake_word} " f"session={session.session_id}")
        return {
            "session_id": session.session_id,
            "status": "session_created",
            "device_id": device_id,
        }
    except Exception as e:
        logger.error(f"唤醒事件处理失败: {e}")
        return {"session_id": "", "status": "error", "error": str(e)}
