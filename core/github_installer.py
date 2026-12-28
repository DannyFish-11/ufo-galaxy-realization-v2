"""
Galaxy — GitHub System Resource Integration
============================================

GitHub is a **first-class system resource** with three roles:

1. **Addon source** — install MCP tools and Skills from GitHub repositories
   (original responsibility, fully preserved via ``GitHubInstaller``).
2. **Knowledge source** — ingest README/docs/manifests from GitHub repos into
   the unified Knowledge Core via ``RAGMemory.ingest_knowledge()``.
3. **Engineering context source** — extract structured repo context for
   planning, coding, and debugging flows via ``GitHubRepoIngester``.

Token is read from the ``GITHUB_TOKEN`` environment variable (or Dashboard
config); it is *never* accepted from chat input.

Key features
------------
* Validate GitHub HTTPS URL, extract owner/repo/ref.
* Shallow-clone or archive-download into
  ``data/github_addons/{owner}/{repo}/{ref}/``.
* Record install metadata (repo, ref, commit, timestamp, sha256) to
  ``data/github_addons/manifest.json``.
* Detect addon type (``mcp_tool.json`` → MCP, ``skill.json`` → Skill).
* Install Python dependencies into a **per-addon venv** (``.galaxy-venv/``,
  created with ``--system-site-packages``).  Never into the host environment
  unless ``GALAXY_ADDON_HOST_DEPS=1`` is set explicitly.
* Reject a third-party ``requirements.txt`` outright when it contains pip
  **options** (``--index-url`` and friends) — the same supply-chain check the
  per-dependency path already applied, which ``-r requirements.txt`` bypassed.
* Register MCP tools into ``MCPDynamicGateway`` / ``MCPLoader``.
* Register Skills into ``SkillLoader``.
* Uninstall and clean up.
* Dry-run mode.
* **Ingest repo content** (README/docs/manifests) into the unified Knowledge
  Core via ``GitHubRepoIngester.ingest_repo()``.
* **Extract engineering context** from GitHub repos via
  ``GitHubRepoIngester.get_repo_context()``.

Environment Variables
---------------------
``GITHUB_TOKEN``         — GitHub personal access token (optional, raises
                           rate-limit to 5000 req/h).
``GITHUB_INSTALL_DIR``   — Override default install root (default:
                           ``$GALAXY_DATA_DIR/github_addons``, or
                           ``<project_root>/data/github_addons`` when no data
                           dir is configured).
``GITHUB_ALLOWLIST``     — Comma-separated owner/repo patterns that are
                           allowed (e.g. ``myorg/*,trusteduser/mcp-*``).
                           Empty means all allowed.
``GITHUB_BLOCKLIST``     — Comma-separated owner/repo patterns that are
                           blocked. Applied after allowlist check.

Constraints
-----------
* C1  — module-level singletons ``github_installer`` and ``github_ingester``.
* C7  — all public methods return ``{"success": bool, ...}``.
* C11 — uses stdlib ``logging``.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import sys

# Used by _run_coro_sync to safely bridge async loader calls from sync installer helpers.
import threading
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.atomic_json import atomic_write_json

# RUF006: retain fire-and-forget create_task results so the event loop's weak
# reference can't let them be garbage-collected mid-execution.
_BACKGROUND_TASKS: set = set()

logger = logging.getLogger("Galaxy.GitHubInstaller")

# ── Constants ─────────────────────────────────────────────────────────────────

_MANIFEST_FILENAME = "manifest.json"
# 契约文件名与接入形态判定都在 core/github_addon_integration.py —— 拆分理由见那边的
# docstring。这里留旧名做别名,别处按旧名引用的地方不用跟着改。
from core.github_addon_integration import MCP_TOOL_MANIFEST as _MCP_TOOL_MANIFEST  # noqa: E402
from core.github_addon_integration import SKILL_MANIFEST as _SKILL_MANIFEST  # noqa: E402
from core.github_addon_integration import (  # noqa: E402
    build_integration,
    cloned_only_results,
    detect_addon_type,
    present_contracts,
    safe_install_dest,
)

# Ingestion size limits — keep chunks small enough for the knowledge store
# while preserving meaningful context.  These are intentionally conservative.
_MAX_INGEST_FILE_SIZE = 8000  # bytes per file written to Knowledge Core
_MAX_CONTEXT_README_SIZE = 4096  # bytes of README returned by get_repo_context
_MAX_MANIFEST_SIZE = 2000  # bytes per manifest file in context result

# 拿下来 / 换上去 / 看有没有新版,都在 core/github_addon_fetch.py。
from core.github_addon_fetch import GITHUB_API_BASE as _GITHUB_API_BASE  # noqa: E402
from core.github_addon_fetch import StagedCheckout  # noqa: E402
from core.github_addon_fetch import build_gh_headers as _build_gh_headers  # noqa: E402
from core.github_addon_fetch import fetch_repo as _fetch_repo  # noqa: E402
from core.github_addon_fetch import get_token as _get_token  # noqa: E402
from core.github_addon_fetch import http_get as _http_get  # noqa: E402
from core.github_addon_fetch import newer_version, remove_tree  # noqa: E402

# Regex for HTTPS GitHub URLs:
#   https://github.com/owner/repo
#   https://github.com/owner/repo.git
#   https://github.com/owner/repo/tree/branch-or-tag
_GH_URL_RE = re.compile(
    r"^https://github\.com/"
    r"(?P<owner>[A-Za-z0-9_.-]+)/"
    r"(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?"
    r"(?:/tree/(?P<ref>[^/?#]+))?"
    r"(?:[/?#].*)?$"
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _get_install_dir() -> Path:
    """安装根。**唯一定义在 ``core.addon_dependency_isolation.addon_root()``。**

    那边拿它当"addon 只能待在这个范围里"的校验基准。两处各读一次环境变量的话,
    哪天有人改了其中一处(加个默认值、改个变量名),校验基准和实际安装位置就分家了 ——
    而分家的那一刻,那道校验会开始拒绝所有合法目录,或者更糟:放过所有目录。
    """
    from core.addon_dependency_isolation import addon_root

    return addon_root()


def _get_allowlist() -> List[str]:
    raw = os.environ.get("GITHUB_ALLOWLIST", "").strip()
    return [p.strip() for p in raw.split(",") if p.strip()] if raw else []


def _get_blocklist() -> List[str]:
    raw = os.environ.get("GITHUB_BLOCKLIST", "").strip()
    return [p.strip() for p in raw.split(",") if p.strip()] if raw else []


def _match_pattern(owner: str, repo: str, patterns: List[str]) -> bool:
    """Return True if owner/repo matches any of the glob patterns."""
    slug = f"{owner}/{repo}"
    for pat in patterns:
        if fnmatch.fnmatch(slug, pat):
            return True
    return False


def _sha256_dir(directory: Path) -> str:
    """Compute a deterministic SHA-256 of all file contents under *directory*."""
    h = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            rel = str(path.relative_to(directory))
            h.update(rel.encode())
            h.update(path.read_bytes())
    return h.hexdigest()


# ── URL Validation ────────────────────────────────────────────────────────────


def parse_github_url(url: str) -> Optional[Dict[str, str]]:
    """Parse a GitHub HTTPS URL and return ``{owner, repo, ref}`` or ``None``."""
    m = _GH_URL_RE.match(url.strip())
    if not m:
        return None
    return {
        "owner": m.group("owner"),
        "repo": m.group("repo").removesuffix(".git"),
        "ref": m.group("ref") or "HEAD",
    }


def validate_repo_url(url: str) -> Dict[str, Any]:
    """Validate a GitHub repo URL and apply allowlist/blocklist rules.

    Returns:
        ``{"valid": True, "owner": ..., "repo": ..., "ref": ...}``
        or ``{"valid": False, "error": ...}``
    """
    parsed = parse_github_url(url)
    if not parsed:
        return {"valid": False, "error": f"Invalid GitHub HTTPS URL: {url!r}"}

    owner, repo = parsed["owner"], parsed["repo"]
    allowlist = _get_allowlist()
    blocklist = _get_blocklist()

    if allowlist and not _match_pattern(owner, repo, allowlist):
        return {
            "valid": False,
            "error": (
                f"Repository {owner}/{repo} is not in GITHUB_ALLOWLIST. "
                "Add it or leave GITHUB_ALLOWLIST empty to allow all."
            ),
        }

    if blocklist and _match_pattern(owner, repo, blocklist):
        return {
            "valid": False,
            "error": f"Repository {owner}/{repo} is blocked by GITHUB_BLOCKLIST.",
        }

    return {"valid": True, **parsed}


# ── Manifest Persistence ──────────────────────────────────────────────────────


class _ManifestStore:
    """Simple JSON manifest for installed addons."""

    def __init__(self, install_dir: Path) -> None:
        self._path = install_dir / _MANIFEST_FILENAME
        self._install_dir = install_dir

    def _load(self) -> Dict[str, Any]:
        if self._path.exists():
            try:
                return json.loads(self._path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Exception suppressed: %s", exc)
        return {"addons": {}}

    def _save(self, data: Dict[str, Any]) -> None:
        self._install_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._path, data, indent=2, ensure_ascii=False)

    def get_all(self) -> Dict[str, Any]:
        return self._load().get("addons", {})

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        return self._load().get("addons", {}).get(name)

    def put(self, name: str, record: Dict[str, Any]) -> None:
        data = self._load()
        data.setdefault("addons", {})[name] = record
        self._save(data)

    def remove(self, name: str) -> None:
        data = self._load()
        data.get("addons", {}).pop(name, None)
        self._save(data)


# ── Dependency Installation(已拆到 core/addon_dependency_isolation.py)────────
#
# 拆分理由见那个模块的 docstring。这里只保留本文件用得到的几个名字。
from core.addon_dependency_isolation import (  # noqa: E402
    add_venv_to_sys_path,
    install_addon_deps,
    venv_python,
)
from core.github_addon_admission import admit_addon_install, approval_mode  # noqa: E402

#: 正在装东西的那条事件循环。注册在工作线程里做(见 :func:`_off_loop`),要跑的协程交回这条循环。
_HOST_LOOP: ContextVar = ContextVar("github_installer_host_loop", default=None)


async def _off_loop(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """在工作线程里跑 *fn*,主循环照常应声。"""
    import asyncio

    _HOST_LOOP.set(asyncio.get_running_loop())
    return await asyncio.to_thread(fn, *args, **kwargs)


def _run_coro_sync(coro: Any, timeout: float) -> Any:
    """在同步函数里等一个协程的结果。

    从 :func:`_off_loop` 进来的,协程回**主循环**跑:加载器顺手排的后台活(刷新能力表、广播)就活在那条
    循环上。另起一条临时循环的话,结果一到手循环就关了,那些活跟着被丢掉。
    没有主循环(脚本、单测)就自己开一条;本线程正跑着循环时换个线程开,绝不堵住它。
    """
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        host = _HOST_LOOP.get()
        if host is None or not host.is_running():
            return asyncio.run(coro)
        future = asyncio.run_coroutine_threadsafe(coro, host)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise

    box: Dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except Exception as exc:  # noqa: BLE001 — 交回调用方那条线程再抛
            box["error"] = exc

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        raise TimeoutError("Timed out waiting for async operation result")
    if "error" in box:
        raise box["error"]
    return box.get("value")


# ── Registration Helpers ──────────────────────────────────────────────────────


def _build_mcp_command(addon_dir: Path, entrypoint: Any) -> List[str]:
    """Resolve an entrypoint value to a launch command list.

    **Python 入口优先用这个 addon 自己的 venv 解释器。** 建了 venv 却仍然拿
    ``sys.executable`` 去起进程,那个 venv 就是摆设:依赖装在 venv 里,跑的却是宿主
    解释器,addon 一 import 就找不到自己的包 —— 装了隔离、没人用隔离,比不装更糟
    (还多一份让人以为已经隔离了的假象)。
    """
    if isinstance(entrypoint, list):
        # Last element is treated as the script path relative to addon_dir
        return [str(addon_dir / part) if i == len(entrypoint) - 1 else part for i, part in enumerate(entrypoint)]
    entrypoint_str = str(entrypoint)
    if entrypoint_str.endswith(".py"):
        python_exe = venv_python(addon_dir) or Path(sys.executable)
        return [str(python_exe), str(addon_dir / entrypoint_str)]
    if entrypoint_str.endswith(".js"):
        node_exec = shutil.which("node") or "node"
        return [node_exec, str(addon_dir / entrypoint_str)]
    return [str(addon_dir / entrypoint_str)]


def _register_mcp_tool(addon_dir: Path, tool_manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Validate *tool_manifest* against the MCP addon contract and register it.

    Validation is performed via :func:`~core.mcp_addon_contract.validate_mcp_addon_contract`
    before any registration attempt.  Invalid manifests are rejected with a
    structured error dict (``{"success": False, "error": ..., "violations": [...]}``)
    without touching MCPLoader or the capability registry.

    After a successful registration the capability registry is
    refreshed automatically by MCPLoader's ``_refresh_capability_registry``.
    """
    # ── Contract validation ──────────────────────────────────────────────────
    try:
        from core.mcp_addon_contract import (  # noqa: F401
            MCPAddonContractError,
            build_mcp_addon_contract_summary,
            validate_mcp_addon_contract,
        )

        contract = validate_mcp_addon_contract(tool_manifest)
        # 与技能包那一侧对称：校验通过的契约摘要进日志，装了什么、权限与入口是什么可追
        logger.debug("mcp_tool.json contract validated: %s", build_mcp_addon_contract_summary(contract))
    except ImportError:
        # Graceful degradation: fall back to minimal field checks if the
        # contract module is unavailable (should never happen in production).
        logger.warning("core.mcp_addon_contract not available; falling back to minimal validation")
        name = tool_manifest.get("name", "")
        if not name:
            return {"success": False, "error": "mcp_tool.json missing 'name' field"}
        entrypoint = tool_manifest.get("entrypoint")
        if not entrypoint:
            return {"success": False, "error": "mcp_tool.json missing 'entrypoint' field"}
        contract = None  # type: ignore[assignment]
    except Exception as exc:  # MCPAddonContractError or TypeError
        logger.debug("Fallback triggered: %s", exc)
        violations = getattr(exc, "violations", [str(exc)])
        addon_name = tool_manifest.get("name", "")
        logger.warning("MCP addon contract validation failed for '%s': %s", addon_name, violations)
        return {
            "success": False,
            "error": f"mcp_tool.json contract validation failed: {exc}",
            "violations": violations,
        }

    # Use normalised values from validated contract when available.
    if contract is not None:
        name = contract.name
        entrypoint = contract.entrypoint
        env_vars: Dict[str, str] = contract.env
    else:
        name = str(tool_manifest.get("name", ""))
        entrypoint = tool_manifest.get("entrypoint")
        env_vars = tool_manifest.get("env", {})

    # Build command
    command = _build_mcp_command(addon_dir, entrypoint)

    try:
        from core.mcp_loader import mcp_loader

        async def _do_load():
            return await mcp_loader.load(
                name=name,
                command=command,
                env=env_vars if env_vars else None,
            )

        result = _run_coro_sync(_do_load(), timeout=60)

        if not result.get("success", False):
            if result.get("server_id"):  # 起不来的那一个别留在加载器里占着名字
                _unregister_mcp_tool(result["server_id"])
            return {"success": False, "name": name, "error": result.get("error") or "MCP 服务器没起来"}

        logger.info("MCP tool '%s' registered via MCPLoader", name)
        reg_info: Dict[str, Any] = {
            "success": True,
            "type": "mcp",
            "name": name,
            "loader": "MCPLoader",
            "server_id": result.get("server_id"),
            "status": result.get("status"),
        }
        if contract is not None:
            reg_info["schema_version"] = contract.schema_version
            reg_info["protocol"] = contract.protocol
            reg_info["transport"] = contract.transport
        return reg_info

    except Exception as exc:
        logger.warning("MCP registration failed for '%s': %s", name, exc)
        return {"success": False, "error": str(exc)}


def _register_skill(addon_dir: Path, skill_manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Register a Skill addon into SkillLoader.

    Validates the manifest against :class:`~core.skill_package_contract.SkillPackageContract`
    (PR-005) before delegating to :class:`~core.skill_loader.SkillLoader`.
    Returns a structured error dict when the contract is violated.
    """
    # ── Contract validation (PR-005) ────────────────────────────────────────
    try:
        from core.skill_package_contract import (
            SkillPackageContractError,
            build_skill_package_contract_summary,
            validate_skill_package_contract,
        )

        contract = validate_skill_package_contract(skill_manifest)
        logger.debug(
            "skill.json contract validated: %s",
            build_skill_package_contract_summary(contract),
        )
    except SkillPackageContractError as exc:
        logger.warning(
            "Skill install rejected — skill.json contract invalid: %s",
            exc.violations,
        )
        return {
            "success": False,
            "error": f"skill.json contract validation failed: {exc.violations}",
            "violations": exc.violations,
            "error_code": exc.error_code,
        }
    except TypeError as exc:
        return {"success": False, "error": str(exc)}

    # Contract validation guarantees 'name' is non-empty; prefer it over 'id' for display.
    name = skill_manifest.get("name") or skill_manifest.get("id", "")

    # Skill 是 **exec_module 进本进程**的(core/skill_loader.py 用 importlib
    # spec_from_file_location + exec_module),不像 MCP 那样起子进程。所以给它
    # 换解释器这条路不存在 —— 能做的是把这个 addon venv 的 site-packages **追加**
    # 到 sys.path,让 skill import 得到自己的依赖,而宿主环境仍然一个包都没多装。
    #
    # 追加而不是插到最前:同名包以宿主的为准,venv 只补宿主没有的。反过来会让一个
    # addon 的 numpy 悄悄盖掉整个进程的 numpy。
    #
    # **说清楚这一层解决了什么、没解决什么**:它解决的是"依赖被装进宿主环境",
    # 不是"第三方代码跑在隔离边界里" —— 后者对 in-process 的 skill 本来就不成立,
    # 那是 core/execution_isolation.py 那条线的问题,不在这次范围内。
    add_venv_to_sys_path(addon_dir)

    try:
        from core.skill_loader import skill_loader

        async def _do_load():
            return await skill_loader.load(str(addon_dir))

        result = _run_coro_sync(_do_load(), timeout=60)

        if result.get("success", False):
            logger.info("Skill '%s' registered via SkillLoader", name)
            return {
                "success": True,
                "type": "skill",
                "name": name,
                "skill_id": result.get("skill_id"),
                "status": result.get("status"),
                "schema_version": skill_manifest.get("schema_version", "1"),
            }
        return {"success": False, "error": result.get("error", "SkillLoader.load failed")}

    except Exception as exc:
        logger.warning("Skill registration failed for '%s': %s", name, exc)
        return {"success": False, "error": str(exc)}


def _register_skill_md(addon_dir: Path) -> Dict[str, Any]:
    """Register a SKILL.md addon via SkillMDLoader."""
    add_venv_to_sys_path(addon_dir)  # 同 _register_skill:进程内加载,只能靠 sys.path
    try:
        from core.skill_md_loader import skill_md_loader

        async def _do_load():
            return await skill_md_loader.load(str(addon_dir))

        result = _run_coro_sync(_do_load(), timeout=60)
        if not result.get("success", False):
            return {"success": False, "error": result.get("error", "SkillMDLoader.load failed")}
        return {
            "success": True,
            "type": "skill_md",
            "name": result.get("name") or addon_dir.name,
            "skill_id": result.get("skill_id"),
            "commands_count": result.get("commands_count", 0),
        }
    except Exception as exc:
        logger.warning("SKILL.md registration failed for '%s': %s", addon_dir, exc)
        return {"success": False, "error": str(exc)}


def _verify_mcp_install(registration: Dict[str, Any]) -> Dict[str, Any]:
    """Verify MCP server runtime readiness after registration."""
    server_id = registration.get("server_id")
    if not registration.get("success", False) or not server_id:
        return {
            "success": False,
            "checks": {
                "server_started": False,
                "initialize_succeeded": False,
                "tools_list_succeeded": False,
                "smoke_call": {"applicable": False, "passed": False},
            },
            "error": "MCP registration did not return a valid server_id",
        }

    from core.mcp_loader import mcp_loader

    try:
        server = mcp_loader.get_server(server_id) or {}
        server_started = server.get("status") == "running"
        tools = _run_coro_sync(mcp_loader.list_tools(server_id), timeout=30) or []
        tools_list_ok = isinstance(tools, list)

        smoke = {"applicable": False, "passed": False}
        for tool in tools:
            schema = tool.get("inputSchema") or {}
            required = schema.get("required", [])
            if required:
                continue
            smoke_result = _run_coro_sync(
                mcp_loader.call_tool(server_id, tool.get("name", ""), {}),
                timeout=45,
            )
            smoke = {
                "applicable": True,
                "passed": bool(smoke_result.get("success")),
                "tool_name": tool.get("name"),
                "result": smoke_result,
            }
            break

        verified = server_started and tools_list_ok and (not smoke["applicable"] or smoke["passed"])
        return {
            "success": verified,
            "checks": {
                "server_started": server_started,
                "initialize_succeeded": server_started,
                "tools_list_succeeded": tools_list_ok,
                "smoke_call": smoke,
            },
            "server_id": server_id,
            "tools_count": len(tools) if isinstance(tools, list) else 0,
        }
    except Exception as exc:
        return {
            "success": False,
            "checks": {
                "server_started": False,
                "initialize_succeeded": False,
                "tools_list_succeeded": False,
                "smoke_call": {"applicable": False, "passed": False},
            },
            "error": str(exc),
        }


def _verify_callable_skill_install(
    registration: Dict[str, Any],
    skill_manifest: Dict[str, Any],
) -> Dict[str, Any]:
    """Verify callable skill runtime readiness after registration."""
    skill_id = registration.get("skill_id") or skill_manifest.get("id")
    if not registration.get("success", False) or not skill_id:
        return {
            "success": False,
            "checks": {
                "loader_recognized": False,
                "contract_valid": False,
                "handler_executable": False,
                "smoke_execution": {"applicable": False, "passed": False},
            },
            "error": "Skill registration did not return a valid skill_id",
        }

    from core.skill_loader import skill_loader
    from core.skill_package_contract import validate_skill_package_contract

    try:
        validate_skill_package_contract(skill_manifest)
        contract_valid = True
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        contract_valid = False

    loaded = skill_loader.get_skill(skill_id) or {}
    loader_recognized = bool(loaded)
    handler_executable = loaded.get("status") == "loaded"

    required = [
        p.get("name") for p in skill_manifest.get("parameters", []) if isinstance(p, dict) and p.get("required")
    ]
    smoke = {"applicable": False, "passed": False}
    if not required and handler_executable:
        smoke_result = _run_coro_sync(skill_loader.execute(skill_id), timeout=30)
        smoke = {"applicable": True, "passed": bool(smoke_result.get("success")), "result": smoke_result}

    verified = (
        loader_recognized and contract_valid and handler_executable and (not smoke["applicable"] or smoke["passed"])
    )
    return {
        "success": verified,
        "checks": {
            "loader_recognized": loader_recognized,
            "contract_valid": contract_valid,
            "handler_executable": handler_executable,
            "smoke_execution": smoke,
        },
        "skill_id": skill_id,
    }


def _verify_skill_md_install(registration: Dict[str, Any]) -> Dict[str, Any]:
    """Verify SKILL.md runtime readiness after registration."""
    skill_id = registration.get("skill_id")
    if not registration.get("success", False) or not skill_id:
        return {
            "success": False,
            "checks": {
                "loader_recognized": False,
                "contract_valid": False,
                "command_executable": False,
                "smoke_execution": {"applicable": False, "passed": False},
            },
            "error": "SKILL.md registration did not return a valid skill_id",
        }

    from core.skill_md_loader import skill_md_loader

    skill = skill_md_loader.get_skill(skill_id) or {}
    commands = skill.get("commands") or []
    loader_recognized = bool(skill)
    contract_valid = isinstance(skill.get("name"), str) and bool(skill.get("name")) and isinstance(commands, list)
    # 只有说明、没有命令的 SKILL.md 是正经写法(教模型怎么做一件事),读得进来就算装好。
    # 有没有命令照实记着,不拿它判成败。
    has_commands = len(commands) > 0

    # SKILL.md command execution can trigger external side effects (network, shell).
    # Verification therefore records command readiness but skips automatic smoke execution
    # unless an explicit safe-smoke contract is added in the future.
    return {
        "success": loader_recognized and contract_valid,
        "checks": {
            "loader_recognized": loader_recognized,
            "contract_valid": contract_valid,
            "command_executable": has_commands,
            "smoke_execution": {"applicable": False, "passed": False, "reason": "shell skill smoke skipped by policy"},
        },
        "skill_id": skill_id,
        "commands_count": len(commands),
    }


def _publish_install_truth(payload: Dict[str, Any]) -> None:
    """Push structured install truth to operator-visible surfaces (best effort)."""
    try:
        from core.state_event_bus import StateEventType, emit

        emit(StateEventType.GENERIC, "github_installer", {"event": "github_install_result", **payload})
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)

    try:
        import asyncio

        from core.routes._shared import broadcast_event

        async def _do_broadcast() -> None:
            await broadcast_event("github_install_update", payload)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_do_broadcast())
            return
        _bt = loop.create_task(_do_broadcast())
        _BACKGROUND_TASKS.add(_bt)
        _bt.add_done_callback(_BACKGROUND_TASKS.discard)
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)


def _unregister_mcp_tool(name: str) -> bool:
    try:
        from core.mcp_loader import mcp_loader

        _run_coro_sync(mcp_loader.unload(name), timeout=30)
        return True
    except Exception as exc:
        logger.debug("MCP unregister '%s': %s", name, exc)
        return False


def _unregister_skill(name: str) -> bool:
    try:
        from core.skill_loader import skill_loader

        _run_coro_sync(skill_loader.unload(name), timeout=30)
        return True
    except Exception as exc:
        logger.debug("Skill unregister '%s': %s", name, exc)
        return False


def _unregister_skill_md(name: str) -> bool:
    from core.skill_md_loader import skill_md_loader

    async def _unload() -> Dict[str, Any]:  # unload 顺手排刷新,要有循环在跑
        return skill_md_loader.unload(name)

    return bool(_run_coro_sync(_unload(), timeout=30).get("success"))


def _unregister_addon(record: Dict[str, Any]) -> None:
    """从加载器里拿掉。加载器认的是注册时给的编号,不是显示用的名字(两者可以不同:大小写、空格)。"""
    registration = record.get("registration") or {}
    name = record.get("name", "")
    if record.get("type") == "mcp":
        _unregister_mcp_tool(registration.get("server_id") or name)
    elif record.get("type") == "skill":
        _unregister_skill(registration.get("skill_id") or name)
    elif record.get("type") == "skill_md":
        _unregister_skill_md(registration.get("skill_id") or name)


def _register_addon(addon_type: str, dest: Path, manifest: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """按类型注册并自证,返回 ``(registration, verification)``。装、换新失败后放回旧的、重启后重新接上,都走这里。"""
    if addon_type == "mcp":
        registration = _register_mcp_tool(dest, manifest)
        return registration, _verify_mcp_install(registration)
    if addon_type == "skill":
        registration = _register_skill(dest, manifest)
        return registration, _verify_callable_skill_install(registration, manifest)
    if addon_type == "skill_md":
        registration = _register_skill_md(dest)
        return registration, _verify_skill_md_install(registration)
    # 以项目完整形式接进来:没有契约,也就没有"注册"这一步。
    # 两份结果都不带 error —— 理由见 github_addon_integration。
    return cloned_only_results()


# ── Main Installer Class ───────────────────────────────────────────────────────


class GitHubInstaller:
    """Singleton installer for GitHub-sourced MCP tools and Skills.

    Usage::

        from core.github_installer import github_installer
        result = await github_installer.install("https://github.com/owner/repo")
    """

    _instance: Optional[GitHubInstaller] = None

    def __init__(self) -> None:
        self._install_dir = _get_install_dir()
        self._manifest = _ManifestStore(self._install_dir)
        logger.debug("GitHubInstaller initialised, install_dir=%s", self._install_dir)

    @classmethod
    def get_instance(cls) -> "GitHubInstaller":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    # ── Public API ────────────────────────────────────────────────────────

    async def install(
        self,
        url: str,
        ref: Optional[str] = None,
        addon_type: Optional[str] = None,  # "mcp" | "skill" | None (auto-detect)
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Install a GitHub repo as an MCP tool or Skill.

        Args:
            url: GitHub HTTPS URL (with optional /tree/<ref>).
            ref: Override branch/tag/commit (takes precedence over URL).
            addon_type: Force type ("mcp" | "skill"). Auto-detected otherwise.
            dry_run: Validate and preview without actually installing.

        Returns:
            ``{"success": bool, "name": str, "type": str, ...}``
        """
        from core.skill_md_loader import skill_md_loader

        folder = skill_md_loader.folder_of(url)
        if folder is not None:
            return await self._install_local_skill(folder, dry_run)

        # 1. Validate URL
        validation = validate_repo_url(url)
        if not validation["valid"]:
            return {"success": False, "error": validation["error"]}

        owner = validation["owner"]
        repo = validation["repo"]
        effective_ref = ref or validation["ref"]

        logger.info(
            "install | owner=%s repo=%s ref=%s dry_run=%s",
            owner,
            repo,
            effective_ref,
            dry_run,
        )

        if dry_run:
            return {
                "success": True,
                "dry_run": True,
                "owner": owner,
                "repo": repo,
                "ref": effective_ref,
                "message": "Dry-run: URL is valid and would be installed.",
            }

        # 1b. 要不要先问人。名单内免确认,名单外(allowlist 为空时)问一句。
        #     只收紧不放宽:allowlist 非空而不命中,上面的 validate_repo_url 已经硬拒了。
        admission = await admit_addon_install(owner, repo, effective_ref)
        if not admission.allowed:
            return {"success": False, "error": admission.reason, "admission_rule": admission.rule}

        # 2. 算出落点。两头都堵(纯点号的 ref 段 + 归一化后必须在根下),
        #    判定在 github_addon_integration 那一处。越界的那次连目录都不建。
        dest, refusal = safe_install_dest(self._install_dir, owner, repo, effective_ref)
        if dest is None:
            return {"success": False, "error": refusal, "install_state": "refused"}

        # 同一个地址再装一次 = 更新。新的先放旁边,真能用了旧的才丢。
        previous = next((a for a in self._manifest.get_all().values() if a.get("install_path") == str(dest)), None)
        checkout = StagedCheckout(dest)
        try:
            return await self._install_from(
                checkout, previous, owner=owner, repo=repo, effective_ref=effective_ref, addon_type=addon_type
            )
        finally:
            checkout.finish()

    async def _install_from(
        self,
        checkout: StagedCheckout,
        previous: Optional[Dict[str, Any]],
        *,
        owner: str,
        repo: str,
        effective_ref: str,
        addon_type: Optional[str],
    ) -> Dict[str, Any]:
        """人点过头之后的那一段:拿下来 → 查清单 → 换上去 → 装依赖 → 注册并自证 → 记账。"""
        from core import mcp_tool_pins
        from core.mcp_loader import mcp_loader

        dest = checkout.dest
        kept = "原来装的那份没动,还在用。" if previous else ""

        # 3. 拿下来。最长两分钟,放到线程里 —— 在事件循环里等的话,这两分钟整个后端都不应声。
        commit_sha = await _off_loop(_fetch_repo, owner, repo, effective_ref, checkout.new)
        if not commit_sha:
            return {
                "success": False,
                "error": f"没能从 GitHub 拿到 {owner}/{repo}(ref={effective_ref}):连不上 GitHub、仓库或分支不存在,"
                f"或者它是私有的而没配 GITHUB_TOKEN。{kept or '什么都没装。'}",
                "install_state": "fetch_failed",
                "owner": owner,
                "repo": repo,
                "ref": effective_ref,
            }

        # 4. Detect addon type
        mcp_manifest_path = checkout.new / _MCP_TOOL_MANIFEST
        skill_manifest_path = checkout.new / _SKILL_MANIFEST
        detected_type = detect_addon_type(checkout.new, addon_type, root=self._install_dir)

        # 5. Read manifest
        tool_manifest: Dict[str, Any] = {}
        if detected_type == "mcp" and mcp_manifest_path.exists():
            tool_manifest = json.loads(mcp_manifest_path.read_text(encoding="utf-8"))
        elif detected_type == "skill" and skill_manifest_path.exists():
            tool_manifest = json.loads(skill_manifest_path.read_text(encoding="utf-8"))

        # 5a. Early contract validation for MCP addons — reject before installing deps
        if detected_type == "mcp" and mcp_manifest_path.exists():
            try:
                from core.mcp_addon_contract import validate_mcp_addon_contract

                validate_mcp_addon_contract(tool_manifest)
            except Exception as contract_exc:
                logger.debug("Fallback triggered: %s", contract_exc)
                violations = getattr(contract_exc, "violations", [str(contract_exc)])
                logger.warning(
                    "MCP addon contract validation failed for %s/%s: %s",
                    owner,
                    repo,
                    violations,
                )
                return {
                    "success": False,
                    "error": f"mcp_tool.json contract validation failed: {contract_exc}",
                    "violations": violations,
                    "owner": owner,
                    "repo": repo,
                    "ref": effective_ref,
                }

        # 5b. Early contract validation for Skill addons — reject before installing deps
        if detected_type == "skill" and skill_manifest_path.exists():
            if not isinstance(tool_manifest, dict):
                return {
                    "success": False,
                    "error": (
                        "skill.json contract validation failed: "
                        f"skill.json must be a JSON object (dict), got {type(tool_manifest).__name__}"
                    ),
                    "violations": [f"skill.json must be a JSON object (dict), got {type(tool_manifest).__name__}"],
                    "owner": owner,
                    "repo": repo,
                    "ref": effective_ref,
                }
            try:
                from core.skill_package_contract import (
                    SkillPackageContractError,
                    validate_skill_package_contract,
                )

                validate_skill_package_contract(tool_manifest)
            except SkillPackageContractError as contract_exc:
                logger.warning(
                    "Skill package contract validation failed for %s/%s: %s",
                    owner,
                    repo,
                    contract_exc.violations,
                )
                return {
                    "success": False,
                    "error": f"skill.json contract validation failed: {contract_exc}",
                    "violations": contract_exc.violations,
                    "error_code": contract_exc.error_code,
                    "owner": owner,
                    "repo": repo,
                    "ref": effective_ref,
                }

        addon_name = tool_manifest.get("name") or repo

        # 5c. 查过了,换上去。旧的先从加载器里拿掉(MCP 服务器是个在跑的进程,占着旧目录)。
        if previous:
            await _off_loop(_unregister_addon, previous)
        try:
            checkout.swap()
        except OSError as exc:
            await _off_loop(self._put_back, previous)
            return {"success": False, "error": f"换不上去:{exc}。{kept}", "install_state": "swap_failed"}

        # 6. Install dependencies
        deps = tool_manifest.get("dependencies", [])
        deps_result: Dict[str, Any] = {"attempted": False, "success": True, "scope": "none"}
        if detected_type in {"mcp", "skill", "skill_md"} and (deps or (dest / "requirements.txt").exists()):
            # 把**本 installer 实际用的根**传下去。隔离层默认读环境变量,而这个字段
            # 是可注入的(测试里直接赋值);不传的话,注入方的每个合法目录都会被判越界。
            deps_result = await _off_loop(install_addon_deps, dest, deps, root=self._install_dir)

        # 7. Register。人批的是换成新代码,工具清单跟着变是应该的:给它重新钉一次,改了什么写进结果。
        server_id, old_pin = "", {}
        if detected_type == "mcp":
            server_id = mcp_loader._id_for(addon_name)
            old_pin = mcp_tool_pins.release(server_id)
        reg_result, verify_result = await _off_loop(_register_addon, detected_type, dest, tool_manifest)

        addon_name = reg_result.get("name") or addon_name

        # 8. Compute checksum
        checksum = _sha256_dir(dest)

        # 接入形态(mcp / skill / project)、成败、落点状态 —— 判定在
        # core/github_addon_integration.py 那一处。三档是**并列**的,不是
        # "成功/降级"两档:MCP / Skill 是 GitHub 项目的交集,不是它的定义。
        integration, install_success, install_state = build_integration(
            detected_type, reg_result, verify_result, present_contracts(dest, root=self._install_dir)
        )

        # 8b. 新版起不来而旧版本来是好的:放回旧的,别让一次更新把能用的弄没了。
        if not install_success and previous and (previous.get("integration") or {}).get("ok"):
            await _off_loop(_unregister_addon, {"type": detected_type, "name": addon_name, "registration": reg_result})
            checkout.rollback()
            mcp_tool_pins.put_back(server_id, old_pin)
            await _off_loop(self._put_back, previous)
            return {
                "success": False,
                "error": f"新版装上后起不来({integration['detail']}),已经换回原来那份。",
                "install_state": "rolled_back",
                "name": previous.get("name"),
                "commit": previous.get("commit"),
                "registration": reg_result,
                "verification": verify_result,
            }

        # 9. Record in manifest
        record: Dict[str, Any] = {
            "name": addon_name,
            "type": detected_type,
            "owner": owner,
            "repo": repo,
            "ref": effective_ref,
            "commit": commit_sha,
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "install_path": str(dest),
            "checksum": checksum,
            "tool_manifest": tool_manifest,
            "dependency_install": deps_result,
            "registration": reg_result,
            "verification": verify_result,
            # 面板读的就是这一份。必须写进 manifest:列表端点发的是 manifest 记录,
            # 不写的话重启之后界面只能靠 reg/verify 反推 —— 第二处权威。
            "integration": integration,
            "install_state": install_state,
        }
        if previous and previous.get("name") != addon_name:
            self._manifest.remove(previous["name"])  # 新版改了名字:同一个目录不留两条
        self._manifest.put(addon_name, record)

        logger.info(
            "install done | name=%s type=%s form=%s commit=%.8s checksum=%.8s",
            addon_name,
            detected_type,
            integration["form"],
            commit_sha,
            checksum,
        )

        result = {
            "success": install_success,
            "name": addon_name,
            "type": detected_type,
            "owner": owner,
            "repo": repo,
            "ref": effective_ref,
            "commit": commit_sha,
            "install_path": str(dest),
            "checksum": checksum,
            "dependency_install": deps_result,
            "clone": {"success": True, "path": str(dest), "commit": commit_sha},
            "updated_from": (previous or {}).get("commit", ""),
            "tool_changes": mcp_tool_pins.changes_since(old_pin, server_id),
            "classification": {
                "detected_type": detected_type,
                # success=True 说"你要的事办成了",integrable=False 说"别指望能调用它"。
                # 两句话都要在,少哪一句都会被误读。
                "integrable": integration["form"] != "project",
            },
            "integration": integration,
            "install_state": install_state,
            "registration": reg_result,
            "verification": verify_result,
        }
        if not install_success:
            result["failure_reason"] = (
                reg_result.get("error") or verify_result.get("error") or "installation closure did not complete"
            )
        _publish_install_truth(result)
        return result

    async def uninstall(self, name: str) -> Dict[str, Any]:
        """Uninstall an addon by name.

        Returns:
            ``{"success": bool, "name": str, ...}``
        """
        record = self._manifest.get(name)
        if not record:
            from core.skill_md_loader import skill_md_loader

            if (await skill_md_loader.remove(name)).get("success"):  # 本机文件夹装的技能不在这份清单里
                return {"success": True, "name": name, "type": "skill_md"}
            return {"success": False, "error": f"Addon '{name}' not found in manifest."}

        addon_type = record.get("type", "unknown")

        # Unregister
        await _off_loop(_unregister_addon, record)

        # Remove files
        install_path = record.get("install_path", "")
        if install_path and Path(install_path).exists():
            try:
                remove_tree(Path(install_path))
            except Exception as exc:
                logger.warning("Could not remove %s: %s", install_path, exc)

        # Remove from manifest
        self._manifest.remove(name)

        logger.info("uninstall done | name=%s type=%s", name, addon_type)
        return {"success": True, "name": name, "type": addon_type}

    @staticmethod
    def _put_back(previous: Optional[Dict[str, Any]]) -> None:
        """把已经装好的那份重新接回加载器(它的代码在原处,记录也没变)。"""
        if previous:
            _register_addon(
                previous.get("type", ""), Path(previous["install_path"]), previous.get("tool_manifest") or {}
            )

    async def restore_installed(self) -> Dict[str, Any]:
        """后端启动时把装过的重新接上。加载器只在内存里,不接的话重启之后清单上写着"接上了",模型却一个都调不到。

        接不上的照实改掉记录,面板上看得见。项目形态没有可接的东西,跳过。
        """
        restored, failed = [], []
        for name, record in self._manifest.get_all().items():
            if (record.get("integration") or {}).get("form") == "project" or not record.get("install_path"):
                continue
            path, manifest = Path(record["install_path"]), record.get("tool_manifest") or {}
            registration, verification = await _off_loop(_register_addon, record["type"], path, manifest)
            integration, ok, state = build_integration(
                record["type"], registration, verification, present_contracts(path, root=self._install_dir)
            )
            (restored if ok else failed).append(name)
            fresh = {"registration": registration, "verification": verification}
            self._manifest.put(name, {**record, **fresh, "integration": integration, "install_state": state})
        if restored or failed:
            logger.info("GitHub 装的项目重新接上 %d 个,没接上 %d 个 %s", len(restored), len(failed), failed)
        return {"success": not failed, "restored": restored, "failed": failed}

    async def list_addons(self, check_updates: bool = False) -> Dict[str, Any]:
        """装了哪些;``check_updates`` 时顺便问 GitHub 有没有新版(只问,不更新)。

        更新没有另一个入口:拿 ``update_with`` 里的地址再 :meth:`install` 一次,走同一道"先问人"。
        """
        import asyncio

        listing = self.list_installed()
        if not check_updates:
            return listing
        answers = await asyncio.gather(*(asyncio.to_thread(newer_version, a) for a in listing["addons"]))
        listing["addons"] = [
            {
                **a,
                "update": {
                    **u,
                    "update_with": {"url": f"https://github.com/{a['owner']}/{a['repo']}", "ref": a["ref"]},
                },
            }
            for a, u in zip(listing["addons"], answers, strict=True)
        ]
        listing["updates_available"] = [a["name"] for a in listing["addons"] if a["update"]["state"] == "available"]
        return listing

    async def list_tools(self) -> List[Dict[str, Any]]:
        """从 GitHub 装进来的 MCP 服务器,现在各有哪些工具能调。"""
        from core.mcp_loader import mcp_loader

        found: List[Dict[str, Any]] = []
        for record in self._manifest.get_all().values():
            server_id = (record.get("registration") or {}).get("server_id")
            if record.get("type") == "mcp" and server_id:
                found += [{**t, "addon": record["name"]} for t in await mcp_loader.list_tools(server_id)]
        return found

    def list_installed(self) -> Dict[str, Any]:
        """Return all installed addons from the manifest.

        Returns:
            ``{"success": True, "addons": [...]}``
        """
        addons = self._manifest.get_all()
        return {
            "success": True,
            "count": len(addons),
            "addons": list(addons.values()),
        }

    def get_status(self) -> Dict[str, Any]:
        """Return installer status (token configured, install dir, counts).

        Returns:
            ``{"success": True, "token_configured": bool, "install_dir": str, ...}``
        """
        addons = self._manifest.get_all()
        mcp_count = sum(1 for a in addons.values() if a.get("type") == "mcp")
        skill_count = sum(1 for a in addons.values() if a.get("type") == "skill")
        return {
            "success": True,
            "token_configured": bool(_get_token()),
            "install_dir": str(_get_install_dir()),
            "allowlist": _get_allowlist(),
            "blocklist": _get_blocklist(),
            "total_installed": len(addons),
            "mcp_tools": mcp_count,
            "skills": skill_count,
            "approval_mode": approval_mode(),  # 面板要如实说"会不会先问人";判定规则只在准入模块那一处
        }

    @staticmethod
    async def _install_local_skill(folder: Path, dry_run: bool) -> Dict[str, Any]:
        """这台电脑上的 SKILL.md 文件夹。技能是给模型照着做的指令,和装 GitHub 的一样先问人。"""
        from core.approval_gate import request_approval
        from core.skill_md_loader import skill_md_loader

        if dry_run:
            return {"success": True, "dry_run": True, "folder": str(folder)}
        asked = await request_approval(
            key="tool:github__install", target=str(folder), what=f"把 {folder} 装成技能", risk="high"
        )
        if not asked.approved:
            return {"success": False, "error": f"没有装:{asked.reason}"}
        return await skill_md_loader.install(str(folder))

    async def install_dry_run(self, url: str, ref: Optional[str] = None) -> Dict[str, Any]:
        """Validate a URL for installation without actually installing."""
        return await self.install(url, ref=ref, dry_run=True)


# ── Singleton (installer) ──────────────────────────────────────────────────────

github_installer = GitHubInstaller.get_instance()


def get_github_installer() -> GitHubInstaller:
    """Return the module-level installer singleton."""
    return github_installer


# ── GitHub API helpers for ingestion ──────────────────────────────────────────

# Candidate files fetched during repo ingestion (in priority order)
_INGEST_CANDIDATES: List[str] = [
    "README.md",
    "README.rst",
    "README.txt",
    "README",
    "docs/index.md",
    "ARCHITECTURE.md",
    "CONTRIBUTING.md",
    "mcp_tool.json",
    "skill.json",
    "package.json",
    "pyproject.toml",
    "setup.cfg",
]

# File extensions considered "code" for include_code=True ingestion
_CODE_EXTENSIONS: List[str] = [".py", ".ts", ".js", ".go", ".rs", ".java"]


def _fetch_file_content_api(owner: str, repo: str, path: str, ref: str = "HEAD") -> Optional[str]:
    """Fetch a single file's decoded text content via the GitHub contents API.

    Returns the UTF-8 decoded file content, or ``None`` if the request
    fails or the file is not found.
    """
    import base64

    url = f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{path}"
    if ref and ref != "HEAD":
        url += f"?ref={ref}"
    try:
        status, body = _http_get(url, _build_gh_headers())
        if status != 200:
            return None
        data = json.loads(body)
        # GitHub returns base64-encoded content with newlines
        encoded = data.get("content", "")
        if not encoded:
            return None
        return base64.b64decode(encoded.replace("\n", "")).decode("utf-8", errors="replace")
    except Exception as exc:
        logger.debug("_fetch_file_content_api %s/%s/%s failed: %s", owner, repo, path, exc)
        return None


def _fetch_repo_metadata_api(owner: str, repo: str) -> Dict[str, Any]:
    """Fetch repository metadata from the GitHub repos API.

    Returns a dict with ``description``, ``topics``, ``language``,
    ``default_branch``, ``stargazers_count``, and ``html_url`` keys.
    Returns an empty dict on failure.
    """
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{repo}"
    try:
        status, body = _http_get(url, _build_gh_headers())
        if status != 200:
            return {}
        data = json.loads(body)
        return {
            "description": data.get("description") or "",
            "topics": data.get("topics") or [],
            "language": data.get("language") or "",
            "default_branch": data.get("default_branch") or "main",
            "stargazers_count": data.get("stargazers_count", 0),
            "html_url": data.get("html_url") or f"https://github.com/{owner}/{repo}",
        }
    except Exception as exc:
        logger.debug("_fetch_repo_metadata_api %s/%s failed: %s", owner, repo, exc)
        return {}


# ── Knowledge Resource: GitHubRepoIngester ────────────────────────────────────


def _read_or_not(owner: str, repo: str, read: bool) -> Dict[str, Any]:
    if read:
        return {"success": True}
    # 三种情况从接口的回应分不清,一并说
    why = "仓库不存在、是私有的(要配 GITHUB_TOKEN),或这会儿连不上 GitHub"
    return {"success": False, "error": f"{owner}/{repo} 什么都没读到:{why}"}


class GitHubRepoIngester:
    """GitHub repository knowledge and engineering context resource.

    This class elevates GitHub from an addon installer path to a first-class
    system resource with two additional roles:

    * **Knowledge source** — ingest README/docs/manifests from GitHub
      repositories into the unified Knowledge Core via
      ``RAGMemory.ingest_knowledge()``.  Source attribution is always
      ``github://{owner}/{repo}`` so consumers can identify GitHub-origin
      knowledge.

    * **Engineering context source** — retrieve structured repo context
      (README, description, topics, manifests) for use by planning, coding,
      and debugging flows.

    Addon installation remains the responsibility of :class:`GitHubInstaller`.
    This class does **not** duplicate that path.

    Usage::

        from core.github_installer import get_github_ingester
        result = await ingester.ingest_repo("https://github.com/owner/repo")
        ctx    = ingester.get_repo_context("https://github.com/owner/repo")
    """

    _instance: Optional["GitHubRepoIngester"] = None

    def __init__(self) -> None:
        logger.debug("GitHubRepoIngester initialised")

    @classmethod
    def get_instance(cls) -> "GitHubRepoIngester":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    # ── Public API ─────────────────────────────────────────────────────────

    async def ingest_repo(
        self,
        url: str,
        ref: Optional[str] = None,
        include_code: bool = False,
    ) -> Dict[str, Any]:
        """Ingest a GitHub repository into the unified Knowledge Core.

        Fetches README, key docs, and manifest files from the repository
        and writes each piece of content into the unified Knowledge Core
        via ``RAGMemory.ingest_knowledge()``.  Source attribution is set
        to ``github://{owner}/{repo}`` on every ingested chunk so that
        downstream consumers can identify GitHub-origin knowledge.

        Does **not** install the repository as an addon; that path belongs
        to :class:`GitHubInstaller`.

        Args:
            url:          GitHub HTTPS repository URL.
            ref:          Branch, tag, or commit SHA (optional).
            include_code: If ``True``, also ingest ``*.py``/``*.ts`` etc.
                          source files found in the repo root.  Default is
                          ``False`` because code files can be very large.

        Returns:
            ``{"success": bool, "owner": str, "repo": str, "ref": str,
               "ingested_count": int, "entry_ids": [...], "source": str}``
        """
        # 逐个文件联网取,放到线程里,不占后端的事件循环
        return await asyncio.to_thread(self._ingest_repo, url, ref, include_code)

    def _ingest_repo(self, url: str, ref: Optional[str], include_code: bool) -> Dict[str, Any]:
        # 1. Validate URL
        validation = validate_repo_url(url)
        if not validation["valid"]:
            return {"success": False, "error": validation["error"]}

        owner = validation["owner"]
        repo = validation["repo"]
        effective_ref = ref or validation["ref"]
        source_label = f"github://{owner}/{repo}"

        # 2. Fetch repo metadata for enriched context
        meta = _fetch_repo_metadata_api(owner, repo)

        entry_ids: List[str] = []
        ingested_files: List[str] = []

        # 3. Build the list of files to fetch
        candidates = list(_INGEST_CANDIDATES)
        if include_code:
            # Add code files from root listing (best-effort via API)
            try:
                root_url = f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/contents/"
                status, body = _http_get(root_url, _build_gh_headers())
                if status == 200:
                    items = json.loads(body)
                    for item in items:
                        if item.get("type") == "file":
                            name = item.get("name", "")
                            if any(name.endswith(ext) for ext in _CODE_EXTENSIONS):
                                if name not in candidates:
                                    candidates.append(name)
            except Exception as exc:
                logger.debug("ingest_repo root listing failed: %s", exc)

        # 4. Fetch and ingest each candidate file
        try:
            from core.rag_memory import RAGMemory

            rag = RAGMemory()
        except Exception as exc:
            logger.warning("ingest_repo: RAGMemory unavailable: %s", exc)
            rag = None

        for path in candidates:
            content = _fetch_file_content_api(owner, repo, path, effective_ref)
            if not content:
                continue
            # Truncate very large files to avoid overwhelming the knowledge store
            if len(content) > _MAX_INGEST_FILE_SIZE:
                content = content[:_MAX_INGEST_FILE_SIZE] + "\n...[truncated]"

            tags = ["github", f"github_repo:{owner}/{repo}", f"file:{path}"]
            if meta.get("topics"):
                tags += [f"topic:{t}" for t in meta["topics"][:5]]

            chunk_text = (
                f"# GitHub Repository: {owner}/{repo}\n" f"File: {path}\n" f"Source: {source_label}\n\n" f"{content}"
            )
            metadata = {
                "owner": owner,
                "repo": repo,
                "ref": effective_ref,
                "file": path,
                "html_url": f"https://github.com/{owner}/{repo}/blob/{effective_ref}/{path}",
                "description": meta.get("description", ""),
                "language": meta.get("language", ""),
            }

            if rag is not None:
                try:
                    entry_id = rag.ingest_knowledge(
                        content=chunk_text,
                        source=source_label,
                        source_type="github_repo",
                        tags=tags,
                        metadata=metadata,
                    )
                    entry_ids.append(entry_id)
                    ingested_files.append(path)
                except Exception as exc:
                    logger.warning(
                        "ingest_repo: failed to ingest %s/%s/%s: %s",
                        owner,
                        repo,
                        path,
                        exc,
                    )
            else:
                ingested_files.append(path)

        logger.info(
            "ingest_repo done | %s/%s ref=%s files=%d",
            owner,
            repo,
            effective_ref,
            len(ingested_files),
        )
        return {
            **_read_or_not(owner, repo, bool(ingested_files)),
            "owner": owner,
            "repo": repo,
            "ref": effective_ref,
            "source": source_label,
            "source_type": "github_repo",
            "ingested_count": len(ingested_files),
            "ingested_files": ingested_files,
            "entry_ids": entry_ids,
            "description": meta.get("description", ""),
            "language": meta.get("language", ""),
            "topics": meta.get("topics", []),
        }

    def get_repo_context(
        self,
        url: str,
        ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Extract structured engineering context from a GitHub repository.

        Fetches the README and key manifest files via the GitHub API and
        returns them as a structured context dict that can be injected into
        planning, coding, or debugging flows.  No content is persisted to
        the Knowledge Core; for persistent ingestion use :meth:`ingest_repo`.

        Args:
            url: GitHub HTTPS repository URL.
            ref: Branch, tag, or commit SHA (optional).

        Returns:
            ``{"success": bool, "owner": str, "repo": str, "ref": str,
               "source": str, "source_type": str, "context": {...}}``

            The ``context`` dict contains:
            * ``readme``       — README text (first 4 KB) or empty string.
            * ``description``  — repository description from GitHub.
            * ``language``     — primary language.
            * ``topics``       — list of repository topic strings.
            * ``default_branch`` — default branch name.
            * ``manifests``    — dict of {filename: parsed_json_or_text} for
                                 ``mcp_tool.json``, ``skill.json``,
                                 ``package.json``, ``pyproject.toml``.
            * ``html_url``     — canonical GitHub URL for the repo.
        """
        # 1. Validate URL
        validation = validate_repo_url(url)
        if not validation["valid"]:
            return {"success": False, "error": validation["error"]}

        owner = validation["owner"]
        repo = validation["repo"]
        effective_ref = ref or validation["ref"]
        source_label = f"github://{owner}/{repo}"

        # 2. Repo metadata
        meta = _fetch_repo_metadata_api(owner, repo)

        # 3. README
        readme_content = ""
        for readme_path in ("README.md", "README.rst", "README.txt", "README"):
            text = _fetch_file_content_api(owner, repo, readme_path, effective_ref)
            if text:
                readme_content = text[:_MAX_CONTEXT_README_SIZE]
                break

        # 4. Manifests
        manifests: Dict[str, Any] = {}
        for mfile in ("mcp_tool.json", "skill.json", "package.json"):
            text = _fetch_file_content_api(owner, repo, mfile, effective_ref)
            if text:
                try:
                    manifests[mfile] = json.loads(text)
                except Exception as exc:
                    logger.debug("Fallback triggered: %s", exc)
                    manifests[mfile] = text
        for mfile in ("pyproject.toml", "setup.cfg"):
            text = _fetch_file_content_api(owner, repo, mfile, effective_ref)
            if text:
                manifests[mfile] = text[:_MAX_MANIFEST_SIZE]

        context: Dict[str, Any] = {
            "readme": readme_content,
            "description": meta.get("description", ""),
            "language": meta.get("language", ""),
            "topics": meta.get("topics", []),
            "default_branch": meta.get("default_branch", "main"),
            "manifests": manifests,
            "html_url": meta.get("html_url", f"https://github.com/{owner}/{repo}"),
        }

        logger.info(
            "get_repo_context done | %s/%s ref=%s manifests=%d readme_len=%d",
            owner,
            repo,
            effective_ref,
            len(manifests),
            len(readme_content),
        )
        return {
            **_read_or_not(owner, repo, bool(meta or readme_content or manifests)),
            "owner": owner,
            "repo": repo,
            "ref": effective_ref,
            "source": source_label,
            "source_type": "github_repo",
            "context": context,
        }


# ── Singleton (ingester) ───────────────────────────────────────────────────────

github_ingester = GitHubRepoIngester.get_instance()


def get_github_ingester() -> GitHubRepoIngester:
    """Return the module-level ingester singleton."""
    return github_ingester
