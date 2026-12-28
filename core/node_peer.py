"""core/node_peer.py —— 一个节点(或核心)按 HTTP 地址找另一个节点:它没单独起进程,就在本进程里答。

节点平时不各起一个进程,而是用到哪个在后端里起哪个(``core/node_route_bridge.py``)。可节点之间互相找、核心找
节点,都写的是 ``http://localhost:80xx`` —— 那个端口平时没人听,于是「看屏幕」找不到「文字识别」、多来源查论文
永远「没连上」。这里给它们一个照旧用的 httpx 客户端::

    async with peer_client(timeout=30.0) as client:
        await client.post(f"{NODE_15_OCR_URL}/ocr", json={...})

先照地址连;连不上、而端口又是本机某个节点的,就交给那个节点在本进程里的那份。身份令牌也在这里带上(只给自己人)。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Optional

import httpx

from core.node_route_bridge import CONNECT_TIMEOUT_S, node_host

_LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})


def node_at(url: httpx.URL) -> str:
    """这个本机地址是哪个节点的;不是节点就是空串。"""
    if url.host not in _LOCAL:
        return ""
    from core.port_config import PortConfig

    nodes_dir = Path(__file__).resolve().parent.parent / "nodes"
    for name, port in PortConfig.instance().list_node_ports().items():
        if port == url.port and (nodes_dir / name / "fusion_entry.py").is_file():
            return str(name)
    return ""


def node_url(node_id: str) -> str:
    """这个节点的地址,端口从端口表来(写死的端口会和表对不上)。"""
    from core.port_config import get_node_port

    return f"http://localhost:{get_node_port(node_id)}"


class _Peer(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self._net = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if "authorization" not in request.headers:
            from core.internal_auth import internal_headers_for

            request.headers.update(internal_headers_for(str(request.url)))
        node_id = node_at(request.url)
        if node_id:  # 本机端口:连不上就是没在跑,不用久等
            limits = dict(request.extensions.get("timeout") or {})
            request.extensions = {**request.extensions, "timeout": {**limits, "connect": CONNECT_TIMEOUT_S}}
        try:
            return await self._net.handle_async_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if not node_id:
                raise
            host = await asyncio.to_thread(node_host, node_id)
            if host is None:
                raise
        return await host.answer(request)

    async def aclose(self) -> None:
        await self._net.aclose()


def peer_client(*, timeout: Any = 30.0, headers: Optional[dict] = None) -> httpx.AsyncClient:
    """找别的节点用的 httpx 客户端。只拿它找节点;上外网的请求用普通客户端(那边要走系统代理)。"""
    return httpx.AsyncClient(transport=_Peer(), timeout=timeout, headers=headers)


__all__ = ["node_at", "node_url", "peer_client"]
