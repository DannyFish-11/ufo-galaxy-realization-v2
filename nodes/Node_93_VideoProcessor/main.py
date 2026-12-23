#!/usr/bin/env python3
"""
Node 93: Video Processor
视频处理与分析节点

功能:
1. 视频帧分析（通过多模态 LLM）
2. 关键帧信息提取（基于视频 URL 元数据）
3. 视频内容摘要生成
4. 缩略图生成（Base64 图像处理）
5. 视频元数据提取
6. 支持格式查询
"""

import logging  # auto: ensure module logger is defined
logger = logging.getLogger(__name__)


import asyncio
import os
import base64
import logging
from datetime import datetime, timezone
from typing import List, Dict, Optional, Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx
from nodes.common.url_guard import guarded_async_client

# CORS origins - fall back to wildcard if module unavailable
try:
    from nodes.common.cors_config import get_cors_origins
    _cors_origins = get_cors_origins()
except Exception as exc:
    logger.debug("Fallback triggered: %s", exc)
    _cors_origins = ["*"]

port = int(os.getenv("NODE_93_PORT", "8093"))

NODE_ID = "93"
NODE_NAME = "VideoProcessor"

# Environment variables
NODE_90_VISION_URL = os.getenv("NODE_90_VISION_URL", "http://localhost:8090")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

from nodes.common.main_model import ask, configured
from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Video Processor Node", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_93_VideoProcessor")

# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

MAX_VIDEO_BYTES = 500 * 1024 * 1024


class AnalyzeFrameRequest(BaseModel):
    image_base64: str
    prompt: str = "Describe what is happening in this video frame in detail."


class ExtractFramesRequest(BaseModel):
    video_url: str
    max_frames: int = 8
    strategy: str = "uniform"  # uniform | first_last


class SummarizeVideoRequest(BaseModel):
    frames: List[str]  # list of base64-encoded frame images
    title: Optional[str] = None
    context: Optional[str] = None


class McpCallRequest(BaseModel):
    tool: str
    params: Dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Supported formats
# ---------------------------------------------------------------------------

SUPPORTED_VIDEO_FORMATS = [
    "mp4", "avi", "mov", "mkv", "webm",
    "flv", "wmv", "m4v", "3gp", "ts",
    "mts", "m2ts", "ogv", "rm", "rmvb",
]

SUPPORTED_IMAGE_FORMATS = ["jpg", "jpeg", "png", "webp", "gif", "bmp"]


# ---------------------------------------------------------------------------
# Business logic helpers
# ---------------------------------------------------------------------------

async def _analyze_single_frame(image_base64: str, prompt: str) -> Dict:
    """Analyze a single frame and return a structured result."""
    return {
        "description": await ask(prompt, images=[image_base64], max_tokens=1024),
        "prompt": prompt,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _grab_frames(source: str, max_frames: int, strategy: str) -> Dict:
    """从视频文件里真取出几帧(jpeg base64)。取不出来就抛错。"""
    import cv2

    capture = cv2.VideoCapture(source)
    try:
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = capture.get(cv2.CAP_PROP_FPS) or 0.0
        if not capture.isOpened() or total <= 0 or fps <= 0:
            raise ValueError("这个文件打不开,或者不是视频")
        want = max(1, min(max_frames, total, 32))
        if strategy == "first_last":
            want = min(2, total)
        picks = [round(i * (total - 1) / max(want - 1, 1)) for i in range(want)]
        frames = []
        for index in picks:
            capture.set(cv2.CAP_PROP_POS_FRAMES, index)
            ok, picture = capture.read()
            if not ok:
                continue
            ok, jpeg = cv2.imencode(".jpg", picture)
            if ok:
                frames.append(
                    {
                        "index": index,
                        "timestamp_s": round(index / fps, 2),
                        "image_base64": base64.b64encode(jpeg.tobytes()).decode(),
                    }
                )
        if not frames:
            raise ValueError("视频能打开,但一帧都读不出来")
        return {"duration_s": round(total / fps, 2), "frame_count": len(frames), "frames": frames}
    finally:
        capture.release()


async def _extract_frames(video_url: str, max_frames: int, strategy: str) -> Dict:
    """取关键帧。``video_url`` 是 http(s) 地址(先下载到临时文件)或本机文件路径。"""
    import tempfile

    if not video_url.startswith(("http://", "https://")):
        path = os.path.expanduser(video_url)
        if not os.path.isfile(path):
            raise ValueError(f"没有这个文件:{video_url}")
        return await asyncio.to_thread(_grab_frames, path, max_frames, strategy)
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "video")
        async with guarded_async_client(timeout=60.0) as client:
            async with client.stream("GET", video_url, follow_redirects=True) as resp:
                resp.raise_for_status()
                with open(path, "wb") as f:
                    async for chunk in resp.aiter_bytes():
                        f.write(chunk)
                        if f.tell() > MAX_VIDEO_BYTES:
                            raise ValueError(f"视频超过 {MAX_VIDEO_BYTES // 1024 // 1024} MB,没有处理")
        return await asyncio.to_thread(_grab_frames, path, max_frames, strategy)


async def _summarize_video_from_frames(
    frames: List[str],
    title: Optional[str],
    context: Optional[str],
) -> Dict:
    """Generate a video summary by asking the main model to look at the frames in order."""

    system_context = "You are an expert video analyst."
    if context:
        system_context += f" Context: {context}"

    user_text = (
        f"The following {len(frames)} frames were extracted from a video"
        + (f' titled "{title}"' if title else "")
        + ". Please provide:\n"
        "1. A concise summary of the video content.\n"
        "2. Key events or scenes identified.\n"
        "3. An estimated overall topic or category.\n"
        "4. Any notable objects, people, or text visible."
    )

    summary_text = await ask(user_text, system=system_context, images=frames, max_tokens=2048)

    return {
        "summary": summary_text,
        "frames_analyzed": len(frames),
        "title": title,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# MCP tool dispatch
# ---------------------------------------------------------------------------

_MCP_TOOL_MAP = {
    "analyze_frame": "analyze_frame",
    "extract_frames": "extract_frames",
    "summarize_video": "summarize_video",
    "supported_formats": "supported_formats",
}


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
async def health_check():
    return {
        "status": "healthy",
        "node": "Node_93_VideoProcessor",
        "version": "1.0.0",
        "model_configured": configured(),
        "node_90_vision_url": NODE_90_VISION_URL,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/status")
async def node_status():
    return {
        "node_id": NODE_ID,
        "node_name": NODE_NAME,
        "port": port,
        "status": "running",
        "model_configured": configured(),
        "node_90_vision_url": NODE_90_VISION_URL,
        "supported_video_formats": SUPPORTED_VIDEO_FORMATS,
        "supported_image_formats": SUPPORTED_IMAGE_FORMATS,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/analyze_frame")
async def analyze_frame(request: AnalyzeFrameRequest):
    """Analyze a single video frame (base64 image) using the OpenAI vision API."""
    try:
        result = await _analyze_single_frame(
            request.image_base64,
            request.prompt,
        )
        return {"success": True, **result}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except httpx.HTTPStatusError as exc:
        logger.error("视频地址回了错误: %s", exc)
        raise HTTPException(status_code=502, detail=f"视频地址回了错误: {exc.response.status_code}")
    except Exception as exc:
        logger.error("analyze_frame error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/extract_frames")
async def extract_frames(request: ExtractFramesRequest):
    """从视频里取出几帧图片(网址或本机文件)。"""
    try:
        result = await _extract_frames(
            request.video_url,
            request.max_frames,
            request.strategy,
        )
        return {"success": True, **result}
    except Exception as exc:
        logger.error("extract_frames error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/summarize_video")
async def summarize_video(request: SummarizeVideoRequest):
    """Summarize video content from a list of base64-encoded frames."""
    if not request.frames:
        raise HTTPException(status_code=400, detail="At least one frame is required")
    try:
        result = await _summarize_video_from_frames(
            request.frames,
            request.title,
            request.context,
        )
        return {"success": True, **result}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except httpx.HTTPStatusError as exc:
        logger.error("视频地址回了错误: %s", exc)
        raise HTTPException(status_code=502, detail=f"视频地址回了错误: {exc.response.status_code}")
    except Exception as exc:
        logger.error("summarize_video error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/supported_formats")
async def supported_formats():
    """List all supported video and image formats."""
    return {
        "success": True,
        "video_formats": SUPPORTED_VIDEO_FORMATS,
        "image_formats": SUPPORTED_IMAGE_FORMATS,
    }


@app.post("/mcp/call")
async def mcp_call(request: McpCallRequest):
    """MCP tool dispatch endpoint."""
    tool = request.tool
    params = request.params

    try:
        if tool == "analyze_frame":
            req = AnalyzeFrameRequest(**params)
            result = await _analyze_single_frame(
                req.image_base64, req.prompt
            )
            return {"success": True, "tool": tool, "data": result}

        elif tool == "extract_frames":
            req = ExtractFramesRequest(**params)
            result = await _extract_frames(
                req.video_url, req.max_frames, req.strategy
            )
            return {"success": True, "tool": tool, "data": result}

        elif tool == "summarize_video":
            req = SummarizeVideoRequest(**params)
            if not req.frames:
                return {"success": False, "error": "frames list is empty"}
            result = await _summarize_video_from_frames(
                req.frames, req.title, req.context
            )
            return {"success": True, "tool": tool, "data": result}

        elif tool == "supported_formats":
            return {
                "success": True,
                "tool": tool,
                "data": {
                    "video_formats": SUPPORTED_VIDEO_FORMATS,
                    "image_formats": SUPPORTED_IMAGE_FORMATS,
                },
            }

        else:
            available = list(_MCP_TOOL_MAP.keys())
            return {
                "success": False,
                "error": f"Unknown tool: {tool}",
                "available_tools": available,
            }

    except ValueError as exc:
        return {"success": False, "tool": tool, "error": str(exc)}
    except Exception as exc:
        logger.error("mcp/call error for tool '%s': %s", tool, exc)
        return {"success": False, "tool": tool, "error": str(exc)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=port)
