"""
Node_130_AutonomousCoding - Scheduler fusion entry
Wraps enhancements/coding/autonomous_coding_engine_v2.py for Scheduler discovery.
"""
import os
import sys
import json
import logging
import asyncio

logger = logging.getLogger("Node_130_AutonomousCoding")

def _run_async(coro):
    """Run async coroutine from sync context."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # Already in async context – schedule and block
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(asyncio.run, coro)
            return future.result(timeout=120)
    else:
        return asyncio.run(coro)


def actions() -> dict:
    """``execute`` 认的编码任务(模型的节点目录 nodes__list 照这个列)。回新代码,不替你改原文件;写测试时测试文件存进 workspace_root 并跑一遍。"""
    params = [
        {"name": "description", "type": "str", "required": True, "note": "要做什么"},
        {"name": "target_files", "type": "List[str]", "required": False},
        {"name": "language", "type": "str", "required": False, "note": "默认 python"},
        {"name": "workspace_root", "type": "str", "required": False, "note": "项目目录,默认你的主目录"},
    ]
    words = {
        "generate_code": "按描述写新功能的代码",
        "fix_bug": "修一个 bug",
        "write_tests": "写测试",
        "optimize": "优化代码",
        "refactor": "重构",
        "document": "补文档",
    }
    return {name: {"summary": text, "params": params} for name, text in words.items()}


def execute(action: str, params: dict = None) -> dict:
    """Scheduler entry point – dispatch coding actions to the engine."""
    if params is None:
        params = {}

    try:
        if action in ("status", "help"):
            return {
                "node": "Node_130_AutonomousCoding",
                "status": "running",
                "available_actions": [
                    "generate_code", "fix_bug", "write_tests",
                    "optimize", "refactor", "document",
                ],
            }

        # Map action → CodingTaskType
        from enhancements.coding.autonomous_coding_engine_v2 import (
            CodingContext,
            CodingTaskType,
        )

        task_type_map = {
            "generate_code": CodingTaskType.FEATURE,
            "feature": CodingTaskType.FEATURE,
            "fix_bug": CodingTaskType.BUG_FIX,
            "bug_fix": CodingTaskType.BUG_FIX,
            "write_tests": CodingTaskType.TEST,
            "test": CodingTaskType.TEST,
            "optimize": CodingTaskType.OPTIMIZE,
            "refactor": CodingTaskType.REFACTOR,
            "document": CodingTaskType.DOCUMENT,
        }

        task_type = task_type_map.get(action)
        if task_type is None:
            return {"success": False, "error": f"Unknown action: {action}. Use one of: {list(task_type_map.keys())}"}

        from enhancements.coding.autonomous_coding_engine_v2 import AutonomousCodingEngineV2

        workspace = os.path.expanduser(params.get("workspace_root") or "~")
        engine = AutonomousCodingEngineV2(workspace_root=workspace)
        ctx = CodingContext(
            task_type=task_type,
            description=params.get("description", ""),
            target_files=params.get("target_files", []),
            language=params.get("language", "python"),
            workspace_root=workspace,
        )

        result = _run_async(engine.execute_task(ctx))
        return {
            "success": result.success,
            "code_changes": result.code_changes,
            "explanation": result.explanation,
            "quality_score": result.quality_score,
            "error": "；".join(result.errors),
            "errors": result.errors,
            "warnings": result.warnings,
        }

    except Exception as e:
        logger.error(f"Execute {action} failed: {e}")
        return {"success": False, "error": str(e)}


def analyze(params: dict = None) -> dict:
    """Convenience wrapper for code analysis.

    The underlying engine has no dedicated analysis task type; map to the
    closest supported capability (REFACTOR, which inspects/rewrites code)
    rather than dispatching an "analyze" action that task_type_map cannot
    resolve and that always failed with "Unknown action".
    """
    return execute("refactor", params)
