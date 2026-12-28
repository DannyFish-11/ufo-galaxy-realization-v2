"""``github__*`` 工具的执行。

原来写了两份(``core/openclawd.py`` 和 ``core/capabilities/canonical_dispatcher.py``),后来加的 ``ingest`` / ``context``
只加进了前一份,而工具调用实际走后一份 —— 模型看得到这两个工具,一调就是「不认识这个动作」。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict

logger = logging.getLogger("Galaxy.GitHubTools")


async def run_github_tool(action: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """``action`` 是去掉 ``github__`` 的名字;回 ``{"success": bool, ...}``。"""
    try:
        from core.github_installer import get_github_installer

        installer = get_github_installer()

        if action == "install":
            url = arguments.get("url", "")
            if not url:
                return {"success": False, "error": "github__install requires 'url' argument"}
            result = await installer.install(
                url=url,
                ref=arguments.get("ref"),
                addon_type=arguments.get("type"),
                dry_run=bool(arguments.get("dry_run", False)),
            )
            return result

        elif action == "uninstall":
            name = arguments.get("name", "")
            if not name:
                return {"success": False, "error": "github__uninstall requires 'name' argument"}
            return await installer.uninstall(name)

        elif action == "list":
            return await installer.list_addons(check_updates=bool(arguments.get("check_updates")))

        elif action == "status":
            return installer.get_status()

        elif action == "ingest":
            url = arguments.get("url", "")
            if not url:
                return {"success": False, "error": "github__ingest requires 'url' argument"}
            from core.github_installer import get_github_ingester

            ingester = get_github_ingester()
            return await ingester.ingest_repo(
                url=url,
                ref=arguments.get("ref"),
                include_code=bool(arguments.get("include_code", False)),
            )

        elif action == "context":
            url = arguments.get("url", "")
            if not url:
                return {"success": False, "error": "github__context requires 'url' argument"}
            from core.github_installer import get_github_ingester

            ingester = get_github_ingester()
            return await asyncio.to_thread(ingester.get_repo_context, url=url, ref=arguments.get("ref"))

        else:
            return {
                "success": False,
                "error": (
                    f"Unknown github action: '{action}'. "
                    "Valid actions: install, uninstall, list, status, ingest, context."
                ),
            }
    except Exception as exc:
        logger.warning("github__%s failed: %s", action, exc)
        return {"success": False, "error": str(exc)}
