"""core/routes/onboarding.py — 设备接入平面的对外接口(面板用;智能体用 devices__* 工具)。

  GET    /api/v1/onboarding/overview                    成员(按角色分组)+ 候选 + 汇总
  GET    /api/v1/onboarding/cards                       模型看到的那份:每台成员一张整体卡(devices__list 原样)
  POST   /api/v1/onboarding/plans                       交一份多步计划,等它做完(devices__plan 原样)
  GET    /api/v1/onboarding/plans/{plan_id}             一份计划此刻怎么样(进行中 / 重启后接着做 / 最近做完)
  POST   /api/v1/onboarding/candidates/{id}/join        接入一个候选(body: {"inputs": {...}})
  POST   /api/v1/onboarding/candidates/{id}/ignore      不再提示
  PATCH  /api/v1/onboarding/members/{device_id}         改名(body: {"name": "..."};空 = 用回它自己报的)
  DELETE /api/v1/onboarding/members/{device_id}         移除成员(该收回的都收回)
  POST   /api/v1/onboarding/invite                      邀请新设备(body: {"kind": "phone|watch|laptop|carrier|worker"})
  POST   /api/v1/onboarding/scan                        立即把轮询型来源跑一遍

面板上人点「接入」「移除」本身就是人的确认,所以这里不再二次询问手表
(智能体那条路径会问,见 core/device_onboarding/agent_tools.py)。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

logger = logging.getLogger("Galaxy.API.Onboarding")


class JoinBody(BaseModel):
    inputs: Dict[str, Any] = {}


class InviteBody(BaseModel):
    kind: str


class RenameBody(BaseModel):
    name: str


class PlanBody(BaseModel):
    goal: str = ""
    steps: List[Dict[str, Any]] = []


def _error(where: str, exc: Exception) -> JSONResponse:
    # 完整异常只进服务端日志,对外给稳定的错误码(同 core/routes/pairing.py 的做法)。
    logger.warning("onboarding %s 失败: %s", where, exc, exc_info=True)
    return JSONResponse({"success": False, "error": "内部错误,见服务端日志", "error_code": where}, status_code=500)


def create_router(service_manager=None, config=None) -> APIRouter:
    router = APIRouter()

    @router.get("/api/v1/onboarding/overview")
    async def overview(include_ignored: bool = False):
        try:
            from core.device_onboarding.service import get_onboarding_service, onboarding_enabled

            if not onboarding_enabled():
                return JSONResponse({"success": True, "enabled": False})
            return JSONResponse(
                {"success": True, "enabled": True, **get_onboarding_service().overview(include_ignored=include_ignored)}
            )
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_overview", exc)

    @router.get("/api/v1/onboarding/cards")
    async def cards(include_ignored: bool = False):
        """与智能体 ``devices__list`` 同一份结果 —— 人能看到模型眼里每台设备是什么样(排障、面板)。"""
        try:
            from core.device_onboarding.agent_tools import dispatch_devices_tool
            from core.device_onboarding.service import onboarding_enabled

            if not onboarding_enabled():
                return JSONResponse({"success": True, "enabled": False})
            return JSONResponse(await dispatch_devices_tool("list", {"include_ignored": include_ignored}))
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_cards", exc)

    @router.post("/api/v1/onboarding/plans")
    async def run_plan(body: PlanBody):
        """与智能体 ``devices__plan`` 同一份:人(面板、运维)交一份多步计划,做完拿到每一步的结果或没成的原因。"""
        try:
            from core.device_onboarding.agent_tools import dispatch_devices_tool

            out = await dispatch_devices_tool("plan", body.model_dump())
            return JSONResponse(out, status_code=200 if out.get("plan_id") else 400)
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_plan", exc)

    @router.get("/api/v1/onboarding/plans/{plan_id}")
    async def plan_status(plan_id: str):
        try:
            from core.device_onboarding.agent_tools import dispatch_devices_tool

            out = await dispatch_devices_tool("plan", {"plan_id": plan_id})
            return JSONResponse(out, status_code=200 if out.get("plan_id") else 404)
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_plan_status", exc)

    @router.post("/api/v1/onboarding/candidates/{candidate_id}/join")
    async def join(candidate_id: str, body: JoinBody):
        try:
            from core.device_onboarding.service import get_onboarding_service

            out = await get_onboarding_service().join(candidate_id, body.inputs)
            needs = (out.get("outcome") or {}).get("needs") or {}
            if str(needs.get("url") or "").startswith(("http://", "https://")):
                # 人就在这台电脑前点的「接入」:要登录的那一页直接打开(打不开时面板那一行上还有链接)
                import asyncio
                import webbrowser

                await asyncio.to_thread(webbrowser.open, needs["url"])
            return JSONResponse(out, status_code=200 if out.get("candidate") else 404)
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_join", exc)

    @router.post("/api/v1/onboarding/candidates/{candidate_id}/ignore")
    async def ignore(candidate_id: str):
        try:
            from core.device_onboarding.service import get_onboarding_service

            out = get_onboarding_service().ignore(candidate_id)
            return JSONResponse(out, status_code=200 if out.get("success") else 404)
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_ignore", exc)

    @router.patch("/api/v1/onboarding/members/{device_id}")
    async def rename(device_id: str, body: RenameBody):
        try:
            from core.device_onboarding.service import get_onboarding_service

            out = get_onboarding_service().rename(device_id, body.name)
            return JSONResponse(out, status_code=200 if out.get("success") else 404)
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_rename", exc)

    @router.delete("/api/v1/onboarding/members/{device_id}")
    async def remove(device_id: str):
        try:
            from core.device_onboarding.service import get_onboarding_service

            out = await get_onboarding_service().remove(device_id)
            return JSONResponse(out, status_code=200 if out.get("success") else 404)
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_remove", exc)

    @router.post("/api/v1/onboarding/invite")
    async def invite(body: InviteBody):
        try:
            from core.device_onboarding.agent_tools import _invite

            out = _invite({"kind": body.kind})
            return JSONResponse(out, status_code=200 if out.get("success") else 400)
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_invite", exc)

    @router.post("/api/v1/onboarding/scan")
    async def scan():
        try:
            from core.device_onboarding.sources import scan_once

            return JSONResponse({"success": True, "sources": await scan_once()})
        except Exception as exc:  # noqa: BLE001
            return _error("onboarding_scan", exc)

    return router


def create_ha_login_router() -> APIRouter:
    """Home Assistant 登录完回来的那一页。浏览器跳转带不了 Bearer,挂在开放路由组:只认我们自己发起、没用过的 state。"""
    from fastapi.responses import HTMLResponse

    from core.device_onboarding import ha_client, ha_login

    router = APIRouter()

    @router.get(ha_login.CALLBACK)
    async def ha_login_done(code: str = "", state: str = ""):
        from html import escape

        from core.connect_page import page
        from core.device_onboarding.service import get_onboarding_service
        from core.routes.config import ConfigUpdateRequest, update_config

        try:
            got = await ha_login.finish(code, state)
        except ha_client.HAUnavailable as exc:
            return HTMLResponse(page(f"<h2>没有连上 Home Assistant</h2><p class='bad'>{escape(exc.reason)}</p>"))
        await update_config(
            ConfigUpdateRequest(
                config={
                    "HOME_ASSISTANT_URL": got["url"],
                    "HOME_ASSISTANT_TOKEN": got["token"],
                }
            )
        )
        get_onboarding_service().home_assistant_connected(got["then"])
        return HTMLResponse(
            page(
                "<h2>Home Assistant 已接入</h2><p>它管着的家电会自动出现在设备列表里。可以关掉这一页。</p>"
                "<script>setTimeout(()=>window.close(),3000)</script>"
            )
        )

    return router
