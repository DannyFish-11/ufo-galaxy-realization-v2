"""
galaxy_gateway/routes/health.py — Health check and metrics endpoints.

Routes:
  GET /health                          - Basic health check
  GET /api/v1/health                   - Enhanced health (AI module status)
  GET /health/nats                     - NATS control-plane health
  GET /api/v1/gateway/metrics/json     - Gateway metrics (JSON snapshot)
  GET /api/v1/gateway/metrics          - Gateway metrics (Prometheus text)
  GET /gateway/metrics                 - Gateway metrics (Prometheus alias)
"""

import logging
import os
from typing import Any, Dict

from fastapi import APIRouter, Depends
from starlette.requests import Request
from starlette.responses import Response

from core.url_redaction import safe_endpoint
from core.version import __version__
from galaxy_gateway.dependencies import get_llm_router_instance, get_nats_adapter, get_openclawd, get_websocket_manager

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/health")
async def health_check(wsm=Depends(get_websocket_manager)):
    """Basic health check."""
    return {
        "status": "healthy",
        "version": __version__,
        "devices_connected": wsm.get_device_count(),
    }


@router.get("/health/nats")
async def nats_health(request: Request, nats=Depends(get_nats_adapter)):
    """NATS control-plane health — returns bus stats and adapter state."""
    try:
        from core.nats_bus import nats_bus

        bus_stats = nats_bus.get_stats()
    except Exception as exc:
        bus_stats = {"error": str(exc)}

    adapter_stats: Dict[str, Any] = {}
    if nats is not None:
        try:
            adapter_stats = nats.get_stats()
        except Exception as exc:
            adapter_stats = {"error": str(exc)}

    connected = bus_stats.get("connected", False)
    nats_url = safe_endpoint(os.getenv("GALAXY_NATS_URL") or "nats://localhost:4222")
    return {
        "status": "connected" if connected else "disconnected",
        "required": True,
        "nats_url": nats_url,
        "noop_mode": bus_stats.get("noop_mode", True),
        "bus": bus_stats,
        "adapter": adapter_stats,
        "message": (
            "NATS is connected and operating as the internal scheduling mainline."
            if connected
            else f"[ERROR] NATS is REQUIRED but not connected to {nats_url}. " "Start NATS: nats-server -p 4222"
        ),
    }


@router.get("/api/v1/health")
async def enhanced_health_check(
    wsm=Depends(get_websocket_manager),
    openclawd=Depends(get_openclawd),
    llm=Depends(get_llm_router_instance),
):
    """Enhanced health check — includes LLM and AI module status."""
    result: Dict[str, Any] = {
        "status": "healthy",
        "version": __version__,
        "devices_connected": wsm.get_device_count(),
        "ai_modules": {
            "openclawd": "available" if openclawd is not None else "unavailable",
            "llm_router": "available" if llm is not None else "unavailable",
        },
    }
    # 阶段 0（分区可见化）：运维直接看到「是否分区、哪些设备成孤岛、NATS 平面是否在」。
    try:
        from core.node_communication import get_link_observer  # noqa: PLC0415

        result["network_partition"] = get_link_observer().snapshot()
    except Exception:  # noqa: BLE001
        result["network_partition"] = {"error": "observer unavailable"}

    if llm is not None:
        try:
            status = llm.get_status()
            result["llm"] = {
                "providers": status.get("providers", {}),
                "total_calls": status.get("total_calls", 0),
            }
        except Exception:
            pass
    return result


@router.get("/api/v1/gateway/metrics/json")
async def gateway_metrics_json():
    """Return gateway pipeline metrics as a JSON snapshot (Round 7)."""
    from starlette.responses import JSONResponse

    from galaxy_gateway.observability import get_gateway_metrics

    return JSONResponse(get_gateway_metrics().snapshot())


@router.get("/api/v1/gateway/metrics")
@router.get("/gateway/metrics")
async def gateway_metrics_prometheus():
    """Prometheus text-format exposition for gateway pipeline metrics (Round 7)."""
    from galaxy_gateway.observability import get_gateway_metrics

    return Response(
        content=get_gateway_metrics().prometheus_text(),
        media_type="text/plain; charset=utf-8",
    )
