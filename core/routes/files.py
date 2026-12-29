"""设备收发文件的口子(core/file_passing.py)。凭证是签给那台设备的配对令牌,只碰得到自己的单子。

GET   /api/v1/files/transfer?id=&offset=        电脑 → 设备:从 offset 往下取
PUT   /api/v1/files/transfer?id=&offset=        设备 → 电脑:从 offset 往下交
POST  /api/v1/files/transfer                    设备自己发起一次({device_id, name, size, with_words})
GET   /api/v1/files/transfer/state?id=          电脑已经收到多少
POST  /api/v1/files/transfer/state              传完了 / 传不了({id, sha256 | saved_as | error})
"""

from __future__ import annotations

import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from core.file_passing import Transfer, TransferRefused, get_file_passing


class NewTransfer(BaseModel):
    device_id: str
    name: str = ""
    size: int = 0
    #: 跟着一句话来的(core/phone_bridge.py):那句话自己会提到它,不另外说「收到了」
    with_words: bool = False


class Finished(BaseModel):
    id: str
    name: str = ""
    sha256: str = ""
    saved_as: str = ""
    error: str = ""


def _known(request: Request, device_id: str) -> None:
    from core.auth import get_active_tokens, is_auth_enabled
    from core.participant_admission import verify_pairing_capability_token

    if not is_auth_enabled():
        return
    token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not token or not (token in get_active_tokens() or verify_pairing_capability_token(token, device_id)):
        raise HTTPException(401, "要这台设备自己的配对令牌")


def _mine(request: Request, transfer_id: str, to_device: Optional[bool] = None) -> Transfer:
    t = get_file_passing().get(transfer_id)
    if t is None:
        # 单号猜不出来,先说没有不会漏什么;设备要分得清「没有这一单」和「令牌不对」,前者不用再试
        raise HTTPException(404, "没有这一单(取消了,或超过一天了)")
    _known(request, t.device_id)
    if to_device is not None and t.to_device is not to_device:
        raise HTTPException(404, "这一单不是往这个方向传的")
    return t


def create_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/v1/files/transfer")
    async def fetch(request: Request, id: str, offset: int = 0):
        t = _mine(request, id, to_device=True)
        if not os.path.isfile(t.path) or os.path.getsize(t.path) != t.size:
            raise HTTPException(410, "电脑上的这个文件不在了,或改过了")
        if not 0 <= offset <= t.size:
            raise HTTPException(416, "offset 超出了文件大小")
        return StreamingResponse(
            get_file_passing().read(t, offset),
            media_type="application/octet-stream",
            headers={"Content-Length": str(t.size - offset)},
        )

    @router.put("/api/v1/files/transfer")
    async def push(request: Request, id: str, offset: int = 0):
        t = _mine(request, id, to_device=False)
        try:
            return {"received": await get_file_passing().write(t, offset, request.stream())}
        except TransferRefused as exc:
            return JSONResponse({"error": str(exc), "received": get_file_passing().received(t)}, status_code=409)

    @router.post("/api/v1/files/transfer")
    async def begin(request: Request, body: NewTransfer):
        _known(request, body.device_id)
        t = get_file_passing().open(
            body.device_id, to_device=False, name=body.name[:200], size=max(0, body.size), tell=not body.with_words
        )
        return {"id": t.id}

    @router.get("/api/v1/files/transfer/state")
    async def state(request: Request, id: str):
        t = _mine(request, id)
        return {"received": get_file_passing().received(t), "outcome": t.outcome}

    @router.post("/api/v1/files/transfer/state")
    async def finished(request: Request, body: Finished):
        t = _mine(request, body.id)
        try:
            await get_file_passing().finish(
                t, name=body.name, sha256=body.sha256, saved_as=body.saved_as, error=body.error
            )
        except TransferRefused as exc:
            return JSONResponse({"error": str(exc), "received": 0}, status_code=409)
        return {"outcome": t.outcome, "saved_as": t.saved_as}

    return router
