"""core/routes/runtime_takeover.py —— 别的机器把一件活交到这台来干的入口。

``POST /api/v1/runtime/takeover`` 收一份交接信封(``contracts.handoff_envelope_v2``),在本机执行,
回一份 ``contracts.local_takeover_result.LocalTakeoverResult``。信封读不懂或执行不了时回
``success: false`` 加原因,不抛 500。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("Galaxy.Routes.RuntimeTakeover")


def create_router(service_manager=None, config=None) -> APIRouter:  # noqa: ARG001
    router = APIRouter()

    @router.post("/api/v1/runtime/takeover")
    async def runtime_local_takeover(request: Request) -> JSONResponse:
        """接一件交接过来的活,在本机执行并回结果。"""
        payload: Any = None
        try:
            payload = await request.json()
        except Exception as exc:  # noqa: BLE001 — 读不懂的请求体交给下面归一化成失败结果
            logger.warning("交接信封不是合法 JSON: %s", exc)
        try:
            from core.runtime.target_takeover import execute_local_takeover

            # 执行是同步的、可能很久:放到线程里,别占着事件循环。
            result = await asyncio.to_thread(
                execute_local_takeover, payload, capture_governance=True, capture_policy_alignment=False
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("交接执行失败: %s", exc)
            from contracts.local_takeover_result import LocalTakeoverStatus, failure_result

            result = failure_result(reason=f"internal_error:{exc}", status=LocalTakeoverStatus.failed)
        return JSONResponse(content=result.to_dict())

    return router
