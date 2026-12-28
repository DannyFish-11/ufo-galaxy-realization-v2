#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Galaxy — Vision Sampler Service
=================================

Server-side service that pulls frames from Node_95 WebRTC Receiver at a
configurable frame rate, feeds them into the runtime shell as multi-modal
context, and optionally routes any returned action command via command_router.

Usage example::

    from core.services.vision_sampler import run_sampling_session

    result = await run_sampling_session(
        device_id="dev_abc",
        fps=1,
        duration=10,
        prompt="Describe what you see and suggest the next action.",
    )

Environment variables:
    NODE_95_URL  — Base URL of Node_95 WebRTC Receiver.
                   Defaults to ``http://localhost:8095``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger("Galaxy.VisionSampler")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_DEFAULT_NODE_95_URL = "http://localhost:8095"
_DEFAULT_PROMPT = (
    "Observe the current screen or camera view.  "
    "Describe what you see and, if an action is needed, specify it clearly."
)
# Minimum frames-per-second guard to avoid zero/negative interval arithmetic.
_MIN_FPS: float = 0.01
# Accepted URL schemes for NODE_95_URL to prevent SSRF via the env var.
_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _node_95_url() -> str:
    """Return the Node_95 base URL from the environment, with fallback.

    Only ``http://`` and ``https://`` schemes are permitted to prevent
    accidental SSRF via the ``NODE_95_URL`` environment variable.
    """
    raw = os.environ.get("NODE_95_URL", _DEFAULT_NODE_95_URL).rstrip("/")
    try:
        from urllib.parse import urlparse

        scheme = urlparse(raw).scheme.lower()
    except Exception as exc:
        logger.debug("Fallback triggered: %s", exc)
        scheme = ""
    if scheme not in _ALLOWED_SCHEMES:
        logger.warning(
            "VisionSampler: NODE_95_URL scheme '%s' is not allowed; " "falling back to default URL.",
            scheme,
        )
        return _DEFAULT_NODE_95_URL
    return raw


# ---------------------------------------------------------------------------
# Frame fetching
# ---------------------------------------------------------------------------


async def _fetch_frame(client: Any, device_id: str, node_url: str) -> Optional[str]:
    """向 Node_95 要这台设备此刻的画面(base64 的 JPEG);没有就返回 ``None``。"""
    try:
        resp = await client.post(f"{node_url}/get_latest_frame", json={"device_id": device_id, "format": "jpeg"})
        if resp.status_code == 200:
            return resp.json().get("frame_data") or None
        logger.warning("VisionSampler: 没拿到 %s 的画面(HTTP %d):%s", device_id, resp.status_code, resp.text[:200])
    except Exception as exc:  # noqa: BLE001 — 这一帧没拿到,下一帧再试
        logger.warning("VisionSampler: 没拿到 %s 的画面:%s", device_id, exc)
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def run_sampling_session(
    device_id: str,
    fps: Optional[float] = None,
    duration: float = 10.0,
    prompt: Optional[str] = None,
    mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Run a vision sampling session and return a structured result.

    The function pulls frames from Node_95 at *fps* frames per second for
    *duration* seconds, packages them as base64-encoded images into a
    :class:`~core.schemas.multimodal.MultiModalContext`, calls
    ``DesktopPresenceRuntime.handle_request()`` so the canonical runtime shell
    owns the ingress, and — if the response carries an ``action`` payload —
    wraps it in a :class:`~core.schemas.task_envelope.TaskEnvelope` and routes
    it via ``command_router.route_envelope``.

    Args:
        device_id: The target device identifier used to fetch frames.
        fps:       Frames per second to sample.  ``None`` (default) lets the
                   unified modality negotiator auto-pick the rate from the
                   active tier's ``video_in`` state — denser for native video,
                   sparse stills for the frames-bridge, and *no sampling at all*
                   when the tier has no vision.  Pass an explicit ``fps > 0`` to
                   override.  Values above the Node_95 capture rate are silently
                   clamped by the upstream receiver.
        duration:  Total sampling window in seconds (default 10.0).
        prompt:    Optional instruction passed to the runtime shell.  Falls back to a
                    built-in observe-and-suggest prompt when omitted.
        mode:      Optional mode hint forwarded downstream (e.g.
                    ``"observe"``, ``"control"``).

    Returns:
        A dict with the following keys::

            {
                "success": bool,
                "frames_sampled": int,
                "openclawd_response": dict | None,
                "command_result": dict | None,
            }
    """
    effective_prompt = prompt or _DEFAULT_PROMPT
    node_url = _node_95_url()

    # ── 自适配抽帧决策(统一模态协商层驱动，零 per-model 分支)──────────────────
    # 当前档位没有视觉 → 抽帧毫无意义,直接不抽,省算力/带宽;有视觉则按 native /
    # frames_bridge 取合适帧率(native 连续视频送更密,bridge 抽稀疏静帧喂视觉)。
    # 显式传入 fps>0 时尊重调用方;fps=None(默认)则完全交给协商层自适配。
    try:
        from core.modality_bridge import resolve_video_sampling

        should_sample, resolved_fps, video_mode = resolve_video_sampling(fps)
    except Exception as exc:  # noqa: BLE001 — 协商层异常绝不能拖垮采样,退回旧默认
        logger.debug("VisionSampler: 视频协商不可用,退回默认帧率 — %s", exc)
        should_sample, resolved_fps, video_mode = (True, fps or 1.0, "frames_bridge")

    if not should_sample:
        logger.info("VisionSampler: 当前档位无视觉能力(video=%s),跳过抽帧", video_mode)
        return {
            "success": False,
            "frames_sampled": 0,
            "openclawd_response": None,
            "command_result": None,
            "video_mode": video_mode,
            "reason": "当前档位无视觉能力,抽帧被跳过(自适配)",
        }

    interval = max(1.0 / max(resolved_fps, _MIN_FPS), 0.0)

    frames_sampled = 0
    images: List[Any] = []  # List[MultiModalImage]

    # ── Import schemas lazily to avoid circular imports at module load time ──
    try:
        from core.schemas.multimodal import MultiModalContext, MultiModalImage
    except ImportError as exc:
        logger.error("VisionSampler: cannot import multimodal schemas — %s", exc)
        return {
            "success": False,
            "frames_sampled": 0,
            "openclawd_response": None,
            "command_result": None,
            "error": f"Schema import failed: {exc}",
        }

    # ── Collect frames ───────────────────────────────────────────────────────
    from core.node_peer import peer_client

    t_end = time.monotonic() + duration
    async with peer_client(timeout=5.0) as client:
        while time.monotonic() < t_end:
            frame_start = time.monotonic()
            b64 = await _fetch_frame(client, device_id, node_url)
            if b64:
                images.append(MultiModalImage(mime="image/jpeg", data=b64, source="node_95_webrtc"))
                frames_sampled += 1
            await asyncio.sleep(max(0.0, interval - (time.monotonic() - frame_start)))

    if frames_sampled == 0:
        logger.warning(
            "VisionSampler: no frames captured for device=%s — Node_95 may be unreachable",
            device_id,
        )
        return {
            "success": False,
            "frames_sampled": 0,
            "openclawd_response": None,
            "command_result": None,
            "error": "No frames captured; Node_95 may be unreachable.",
        }

    # ── Build MultiModalContext ──────────────────────────────────────────────
    mm_context = MultiModalContext(images=images, metadata={"mode": mode} if mode else {})

    # ── Call runtime shell ───────────────────────────────────────────────────
    runtime_response: Optional[Dict[str, Any]] = None
    try:
        from core.desktop_presence_runtime import get_desktop_presence_runtime

        runtime = get_desktop_presence_runtime()
        # Derive a stable session_id for this sampling run so the carrier can
        # be correlated through the authority chain.
        _session_id = f"vision_sampler_{device_id}"
        runtime_response = await runtime.handle_request(
            message=effective_prompt,
            source="vision_sampler",
            device_id=device_id,
            session_id=_session_id,
            user_id=device_id or "vision_sampler",
            multimodal_context=mm_context,
            entry_mode="local",
        )
        logger.info(
            "VisionSampler: runtime shell processed %d frame(s) for device=%s",
            frames_sampled,
            device_id,
        )
    except Exception as exc:
        logger.error("VisionSampler: runtime shell request failed — %s", exc)
        return {
            "success": False,
            "frames_sampled": frames_sampled,
            # Backward-compat alias retained for callers still reading the
            # historical field name from the pre-runtime-shell path.
            "openclawd_response": None,
            "runtime_response": None,
            "command_result": None,
            "error": f"Runtime shell error: {exc}",
        }

    # ── Route action command if present ─────────────────────────────────────
    command_result: Optional[Dict[str, Any]] = None
    action = None
    if runtime_response:
        action = runtime_response.get("action") or runtime_response.get("metadata", {}).get("action")

    if action and isinstance(action, dict):
        action_device = action.get("device_id") or device_id
        action_command = action.get("command", "")
        action_params = action.get("params") or action.get("payload") or {}

        if action_command:
            try:
                from core.command_router import get_command_router
                from core.schemas.task_envelope import TaskEnvelope

                cmd_router = get_command_router()
                task_id = f"vision_task_{uuid.uuid4().hex[:12]}"
                # PR-1: wrap action command in TaskEnvelope and use route_envelope
                envelope = TaskEnvelope(
                    task_id=task_id,
                    source="vision_sampler",
                    targets=[action_device],
                    tool_name=action_command,
                    args=action_params,
                    metadata={
                        "command_id": f"vision_cmd_{uuid.uuid4().hex[:12]}",
                        "device_id": action_device,
                    },
                )
                command_result = await cmd_router.route_envelope(envelope)
                logger.info(
                    "VisionSampler: routed command=%s to device=%s (success=%s)",
                    action_command,
                    action_device,
                    command_result.get("success"),
                )
            except Exception as exc:
                logger.error("VisionSampler: route_envelope failed — %s", exc)
                command_result = {"success": False, "error": str(exc)}

    return {
        "success": True,
        "frames_sampled": frames_sampled,
        # Backward-compat alias retained for callers still reading the
        # historical field name from the pre-runtime-shell path.
        "openclawd_response": runtime_response,
        "runtime_response": runtime_response,
        "command_result": command_result,
        "video_mode": video_mode,
        "sampled_fps": resolved_fps,
        "streaming_role": "derived_snapshot_bridge_from_continuous_stream",
        "stream_source_authority": "NODE_95_URL",
    }
