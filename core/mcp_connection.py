"""core/mcp_connection.py —— 一台 MCP 服务器的一条连接,协议交给官方 SDK(``mcp``)。

此前是手写的:写一行、读一行,把读到的**下一行**当成回答。服务器一发通知(官方 everything 服务器握手完就发
``tools/list_changed``),之后每个回答都错开一位 —— 问加法得到的是上一句 echo 的结果,还标着成功。
SDK 按 ``id`` 对回答,新旧两代协议、本机进程(stdio)、远程网址(Streamable HTTP / 旧式 SSE)和网页登录(OAuth)都管,
这里只剩三件事:挑哪种接法、让连接活在一个任务里(SDK 的上下文必须同一个任务进出)、把出错说成人话。
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import os
import re
import shutil
import threading
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger("Galaxy.MCP")

#: 连上最多等多久:npx / uvx 第一次要先下载
CONNECT_S = 120.0
#: 远程服务器可能要人在网页上登录
LOGIN_S = 330.0
#: 一次调用最多等多久
CALL_S = 300.0
#: 翻页上限,免得对面的游标永远翻不完
_MAX_PAGES = 100

Changed = Callable[[], Awaitable[None]]


class McpConnectionLost(Exception):
    """连接断了(进程退了 / 会话没了 / 网不通),再连一次可能就好。这次请求对面可能做了也可能没做,所以不替人重发。"""


class McpSessionGone(McpConnectionLost):
    """远程服务器重启过,不认这次会话了。请求没被受理,重连之后可以放心再发一遍。"""


class McpConnection:
    """一条活着的连接。``open`` 之后用 ``ask`` 发请求,``close`` 连同它拉起的进程一起收掉。"""

    def __init__(self, server: Any, on_tools_changed: Optional[Changed] = None) -> None:
        self._server = server
        self._on_tools_changed = on_tools_changed
        self._client: Any = None
        self._task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._closing = asyncio.Event()
        self._refreshing: Optional[asyncio.Task] = None
        self._stderr: collections.deque = collections.deque(maxlen=40)

    # ── 开与关 ────────────────────────────────────────────────────────────

    async def open(self) -> Any:
        """连上并谈好协议版本,返回 SDK 的 ``Client``;连不上就抛带原因的异常,进程已收掉。"""
        self._loop = asyncio.get_running_loop()
        ready: asyncio.Future = self._loop.create_future()
        self._task = self._loop.create_task(self._live(ready), name=f"mcp:{self._server.id}")
        # 还没走第一步就被关掉的任务,里面的 except 一行都不会跑:在外面告诉等着的人,不然要干等到超时
        self._task.add_done_callback(
            lambda _: ready.done() or ready.set_exception(McpConnectionLost("还没连上就被关掉了"))
        )
        limit = LOGIN_S if self._server.url else CONNECT_S
        try:
            return await asyncio.wait_for(ready, limit)
        except asyncio.TimeoutError:
            await self.close()
            raise RuntimeError(self._why(f"{limit:.0f} 秒内没有应答 MCP 握手")) from None
        except asyncio.CancelledError:
            await self.close()
            raise

    async def _live(self, ready: asyncio.Future) -> None:
        listening: Optional[asyncio.Task] = None
        try:
            async with self._connect() as client:
                self._client = client
                if not ready.done():
                    ready.set_result(client)
                listening = asyncio.ensure_future(self._listen(client))
                await self._closing.wait()
                listening.cancel()
        except BaseException as exc:  # noqa: BLE001 — SDK 退出时把真正的原因包在 ExceptionGroup 里
            if not ready.done():
                kind = McpConnectionLost if self._server.url and _is_network(exc) else RuntimeError
                ready.set_exception(kind(self._why(_plain(exc))))
            elif not self._closing.is_set() and not isinstance(exc, asyncio.CancelledError):
                logger.warning("MCP 连接断了 %s: %s", self._server.id, _plain(exc))
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
        finally:
            self._client = None
            if listening is not None:
                listening.cancel()

    async def close(self) -> None:
        """请它退、不退再停(SDK 负责连它拉起的子进程一起停)。"""
        self._closing.set()
        if self._refreshing is not None:
            self._refreshing.cancel()
        task, self._task = self._task, None
        if task is None or task.done():
            return
        if self._client is None:  # 还在握手 / 等人登录:没有可以等它自己收尾的东西
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 15)

    @contextlib.asynccontextmanager
    async def _connect(self):
        from mcp.client import Client
        from mcp_types import Implementation

        async with contextlib.AsyncExitStack() as stack:
            transport = await self._remote(stack) if self._server.url else self._local(stack)
            yield await stack.enter_async_context(
                Client(
                    transport,
                    cache=None,  # 清单由加载器自己存着,变了会重取
                    read_timeout_seconds=CALL_S,
                    client_info=Implementation(name="Galaxy", version="2.0.0"),
                    message_handler=self._on_message,
                )
            )

    def _local(self, stack: contextlib.AsyncExitStack) -> Any:
        from mcp.client.stdio import StdioServerParameters, stdio_client

        srv = self._server
        env = {**os.environ, **(srv.env or {})}
        # Windows 上 npx / uvx 是 .cmd,只给名字起不来,先找到完整路径
        command = shutil.which(srv.command[0], path=env.get("PATH")) or srv.command[0]
        params = StdioServerParameters(
            command=command, args=[*srv.command[1:], *map(str, srv.args or [])], env=env, cwd=srv.cwd or None
        )
        return stdio_client(params, errlog=stack.enter_context(self._catch_stderr()))

    async def _remote(self, stack: contextlib.AsyncExitStack) -> Any:
        """远程服务器。配置里给了 ``Authorization`` 就用它;没给而对面要登录,就在这台电脑的浏览器里登录一次,
        令牌存在数据目录,之后自动续。"""
        import httpx2
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamable_http_client

        srv = self._server
        headers = {str(k): str(v) for k, v in (srv.headers or {}).items()}
        auth = None if any(k.lower() == "authorization" for k in headers) else _browser_login()
        if srv.transport == "sse":
            return sse_client(srv.url, headers=headers, auth=auth)
        http = await stack.enter_async_context(
            httpx2.AsyncClient(headers=headers, auth=auth, timeout=httpx2.Timeout(30, read=CALL_S))
        )
        return streamable_http_client(srv.url, http_client=http, keep_open_on_network_error=True)

    @contextlib.contextmanager
    def _catch_stderr(self):
        """服务器写到 stderr 的话留最后几十行:起不来时那就是原因。不接的话管道写满,它会卡死。"""
        reader, writer = os.pipe()

        def drain() -> None:
            with os.fdopen(reader, "r", encoding="utf-8", errors="replace") as lines:
                for line in lines:
                    self._stderr.append(line.rstrip())
                    logger.debug("[%s] %s", self._server.id, line.rstrip())

        thread = threading.Thread(target=drain, daemon=True, name=f"mcp-stderr:{self._server.id}")
        thread.start()
        with os.fdopen(writer, "w") as sink:
            try:
                yield sink
            finally:
                sink.close()
                thread.join(timeout=0.5)  # 让最后几行进来;孙子进程还攥着管道时不等

    def _why(self, reason: str) -> str:
        said = "\n".join(self._stderr).strip()
        return f"{reason}\n{said}"[:4000] if said else reason

    # ── 对面主动说的话 ────────────────────────────────────────────────────

    async def _on_message(self, message: Any) -> None:
        if getattr(message, "method", "") == "notifications/tools/list_changed":
            self._tools_changed()

    async def _listen(self, client: Any) -> None:
        """2026-07-28 起,工具清单变了要先订阅才会告诉你;旧协议直接发通知(见 :meth:`_on_message`)。"""
        with contextlib.suppress(Exception):
            async with client.listen(tools_list_changed=True) as events:
                async for _event in events:
                    self._tools_changed()

    def _tools_changed(self) -> None:
        """另起一个任务去重取:在收消息的回调里等回答,会等到自己。连着来的几条只取一次。"""
        if self._on_tools_changed is None or (self._refreshing is not None and not self._refreshing.done()):
            return

        async def refresh() -> None:
            await asyncio.sleep(0.2)
            try:
                await self._on_tools_changed()
            except Exception as exc:  # noqa: BLE001
                logger.warning("MCP %s 说工具变了,重取失败: %s", self._server.id, exc)

        self._refreshing = asyncio.ensure_future(refresh())

    # ── 发请求 ────────────────────────────────────────────────────────────

    async def ask(self, call: Callable[[Any], Awaitable[Any]]) -> Dict[str, Any]:
        """``call(client)`` 的结果,按 MCP 线上格式的 dict。连接没了抛 :class:`McpConnectionLost`,其余原样抛。"""
        if self._loop is not None and self._loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self.ask(call), self._loop))
        from mcp.shared.exceptions import ConnectionClosedError, SessionNotFoundError

        client = self._client
        if client is None:
            raise McpConnectionLost("没有连上")
        try:
            result = await call(client)
        except SessionNotFoundError as exc:
            raise McpSessionGone(f"对面已经不认这次会话: {exc}") from exc
        except ConnectionClosedError as exc:
            if self._server.url and self._server.transport != "sse":
                # Streamable HTTP 一次请求一次连接:这次没通不等于连接没了,网好了下一次照用
                raise RuntimeError(f"网络没通: {_plain(exc.__cause__ or exc)}") from exc
            raise McpConnectionLost(self._why(_plain(exc.__cause__ or exc))) from exc
        return result.model_dump(by_alias=True, mode="json", exclude_none=True)

    async def ask_all(self, method: str, key: str) -> List[Dict[str, Any]]:
        """把一份清单翻到底。对面没有这种东西就是空。"""
        found: List[Dict[str, Any]] = []
        cursor = None
        for _ in range(_MAX_PAGES):
            page = await self.ask(lambda client, at=cursor: getattr(client, method)(cursor=at))
            found += page.get(key) or []
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return found


def _browser_login() -> Any:
    from mcp.client.oauth import BrowserAuth, FileOAuthStore

    from core.data_paths import data_path

    return BrowserAuth("Galaxy", store=FileOAuthStore(data_path("mcp_oauth"), encryption_key=None))


def _innermost(exc: BaseException) -> BaseException:
    while getattr(exc, "exceptions", None):
        exc = exc.exceptions[0]  # type: ignore[attr-defined]
    return exc


def _is_network(exc: BaseException) -> bool:
    import httpx2

    exc = _innermost(exc)
    return isinstance(exc, httpx2.TransportError) or isinstance(exc.__cause__, httpx2.TransportError)


def _plain(exc: BaseException) -> str:
    exc = _innermost(exc)
    if isinstance(exc, ModuleNotFoundError) and (exc.name or "").split(".")[0] in {"mcp", "mcp_types", "httpx2"}:
        return "缺 MCP 官方开发包(要 Python 3.11 以上):运行 pip install mcp 后再试"
    return str(exc) or type(exc).__name__


def without_secrets(url: str) -> str:
    """给人看的网址:去掉账号密码和问号后面的参数(有的服务把密钥放在那儿)。"""
    return re.sub(r"//[^/@]*@", "//", url.split("?", 1)[0].split("#", 1)[0])


__all__ = ["CALL_S", "CONNECT_S", "McpConnection", "McpConnectionLost", "McpSessionGone", "without_secrets"]
