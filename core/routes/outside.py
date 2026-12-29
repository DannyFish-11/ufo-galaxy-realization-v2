"""对外的门:别的智能体经 MCP(``/mcp``)或 A2A(``/a2a``)来找它做事。做什么见 :mod:`core.outside_agents`。

两种协议都用官方开发包(新旧两代都答得上);第一次有人敲门才载入,没人用就不占内存。
"""

from __future__ import annotations

import asyncio
import json
import logging
from html import escape
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from core.outside_agents import Refused, caller_of, clean_name, get_desk, grant

logger = logging.getLogger("Galaxy.API.Outside")

MCP_PATH, A2A_PATH, CARD_PATH = "/mcp", "/a2a", "/.well-known/agent-card.json"

_ABOUT = (
    "Galaxy is the user's own assistant. It lives on their computer and can operate it (screen, files, apps, browser), "
    "reach their phone, watch and home devices, and remembers what they told it."
)
_SAY = (
    "Pass what the user wants to Galaxy, in the user's own words; Galaxy decides what to do and how. Do not expand the "
    "message or add steps. Adding a requirement or answering its question is just another message. Returns once it has "
    "replied, or earlier with working=true if that takes a while (then follow with read). Risky steps are confirmed "
    "with the user on their own devices, which can take minutes. Leave conversation out to continue your latest one; "
    "pass any new id to start a fresh one."
)


class _Door:
    """认令牌 → (第一次)把协议那一端搭起来 → 交给它。搭不起来就照实说缺什么。"""

    def __init__(self, build: Any) -> None:
        self._build = build
        self._app: Any = None
        self._keep: Optional["asyncio.Task[None]"] = None
        self._lock: Optional[asyncio.Lock] = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        request = Request(scope)
        caller = caller_of(request.headers.get("authorization", ""))
        if not caller:
            answer = JSONResponse({"error": "unauthorized"}, 401, {"WWW-Authenticate": "Bearer"})
            return await answer(scope, receive, send)
        try:
            app = await self._ready()
        except ImportError as exc:
            return await JSONResponse({"error": f"not installed: {exc}"}, 501)(scope, receive, send)
        from starlette.authentication import AuthCredentials, SimpleUser

        await app({**scope, "user": SimpleUser(caller), "auth": AuthCredentials()}, receive, send)

    async def _ready(self) -> Any:
        self._lock = self._lock or asyncio.Lock()
        async with self._lock:
            if self._app is None or (self._keep and self._keep.done()):
                app, running = await asyncio.to_thread(self._build)
                if running is not None:
                    up = asyncio.get_running_loop().create_future()
                    self._keep = asyncio.create_task(self._hold(running, up))
                    await up
                self._app = app
        return self._app

    @staticmethod
    async def _hold(running: Any, up: "asyncio.Future[None]") -> None:
        try:
            async with running():
                up.set_result(None)
                await asyncio.Event().wait()
        except Exception as exc:  # noqa: BLE001
            if up.done():
                raise
            up.set_exception(exc)


# ── MCP ───────────────────────────────────────────────────────────────────────


def _mcp_app() -> Any:
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.transport_security import TransportSecuritySettings

    server = MCPServer("Galaxy", instructions=_ABOUT)

    def who(ctx: Any) -> str:
        return caller_of((ctx.headers or {}).get("authorization", ""))

    async def held(doing: Any) -> Dict[str, Any]:
        try:
            return await doing
        except Refused as exc:
            raise ToolError(str(exc)) from exc

    async def send(text: str, ctx: Context, conversation: str = "") -> Dict[str, Any]:
        return await held(get_desk().say(who(ctx), text, conversation))

    async def read(ctx: Context, conversation: str = "") -> Dict[str, Any]:
        return await held(get_desk().look(who(ctx), conversation))

    async def stop(ctx: Context, conversation: str = "") -> Dict[str, Any]:
        return await held(get_desk().stop(who(ctx), conversation))

    # 本模块的注解是字符串(from __future__),Context 又是现载入的,SDK 解析不到 —— 直接把类型交给它
    for fn in (send, read, stop):
        fn.__annotations__.update({"ctx": Context, "return": Dict[str, Any]})
        fn.__annotations__.update({k: str for k in ("text", "conversation") if k in fn.__annotations__})
    server.add_tool(send, description=_SAY)
    server.add_tool(
        read,
        description="What Galaxy has replied since your last message; waits a while if it is still working.",
    )
    server.add_tool(stop, description="Stop what Galaxy is doing in this conversation.")
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        # 那道检查防的是「网页借浏览器打到本机上没锁的门」;这扇门每次都要令牌,而手机、内网是用别的主机名来的
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return app, server.session_manager.run


# ── A2A ───────────────────────────────────────────────────────────────────────


def _card(base: str) -> Any:
    from a2a.types.a2a_pb2 import (
        AgentCapabilities,
        AgentCard,
        AgentInterface,
        AgentSkill,
        HTTPAuthSecurityScheme,
        SecurityRequirement,
        SecurityScheme,
        StringList,
    )

    from core.version import __version__

    url = f"{base.rstrip('/')}{A2A_PATH}"
    return AgentCard(
        name="Galaxy",
        description=_ABOUT,
        version=__version__,
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version=v) for v in ("1.0", "0.3")
        ],
        capabilities=AgentCapabilities(streaming=True),
        security_schemes={"bearer": SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(scheme="Bearer"))},
        security_requirements=[SecurityRequirement(schemes={"bearer": StringList()})],
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id="ask", name="Ask Galaxy", description=_SAY, tags=["assistant", "computer", "devices"])],
    )


def _a2a_app() -> Any:
    from a2a.helpers.proto_helpers import new_task_from_user_message, new_text_part
    from a2a.server.agent_execution import AgentExecutor
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes import create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
    from starlette.applications import Starlette

    class Executor(AgentExecutor):
        async def execute(self, context: Any, event_queue: Any) -> None:
            caller, desk = context.call_context.user.user_name, get_desk()
            if context.current_task is None:
                await event_queue.enqueue_event(new_task_from_user_message(context.message))
            task = TaskUpdater(event_queue, context.task_id, context.context_id)
            await task.start_work()
            try:
                said = await desk.say(caller, context.get_user_input(), context.context_id)
                while said["working"]:
                    said = await desk.look(caller, context.context_id)
            except Refused as exc:
                return await task.reject(task.new_agent_message([new_text_part(str(exc))]))
            if said["stopped"]:
                return  # 被叫停的:「已取消」由下面的 cancel 说
            await task.add_artifact([new_text_part(said["text"])], name="reply")
            await task.complete()

        async def cancel(self, context: Any, event_queue: Any) -> None:
            await get_desk().stop(context.call_context.user.user_name, context.context_id)
            await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()

    handler = DefaultRequestHandler(
        agent_executor=Executor(), task_store=InMemoryTaskStore(), agent_card=_card("http://localhost")
    )
    return Starlette(routes=create_jsonrpc_routes(handler, A2A_PATH, enable_v0_3_compat=True)), None


async def _agent_card(request: Request) -> JSONResponse:
    def build() -> Dict[str, Any]:
        from a2a.server.request_handlers.response_helpers import agent_card_to_dict

        return agent_card_to_dict(_card(str(request.base_url)))

    try:
        return JSONResponse(await asyncio.to_thread(build))
    except ImportError as exc:
        return JSONResponse({"error": f"not installed: {exc}"}, 501)


# ── 发令牌的那一页 ────────────────────────────────────────────────────────────


def _token_page(name: str, base: str) -> str:
    token = grant(name)
    header = f"Authorization: Bearer {token}"
    config = json.dumps(
        {"mcpServers": {"galaxy": {"url": base + MCP_PATH, "headers": {"Authorization": f"Bearer {token}"}}}}, indent=2
    )
    command = f'claude mcp add --transport http galaxy {base}{MCP_PATH} --header "{header}"'
    blocks = (
        ("支持 MCP 的(Cursor、Claude Desktop 等),写进它的 MCP 配置", config),
        ("Claude Code,在终端执行", command),
        ("A2A 智能体,给它名片地址和令牌", f"{base}{CARD_PATH}\n{token}"),
    )
    body = "".join(f"<p>{escape(t)}</p><pre>{escape(c)}</pre>" for t, c in blocks)
    return f"<h2>「{escape(name)}」可以来找它了</h2><p><small>90 天有效,这一页只显示一次;不用了跟它说一声就收回。</small></p>{body}"


def create_router() -> APIRouter:
    """这些路径自己认令牌(见 core.auth.SELF_AUTHENTICATING_ENDPOINTS),挂在不带统一鉴权的那一组。"""
    from core import spare_model
    from core.connect_page import page
    from core.oauth_connectors import spend_ticket, ticket_ok

    router = APIRouter()
    router.include_router(spare_model.create_router())  # 接备用模型的那一页:也是浏览器直接打开,凭一次性的票
    router.routes.append(Route(MCP_PATH, _Door(_mcp_app), methods=["GET", "POST", "DELETE"]))
    router.routes.append(Route(A2A_PATH, _Door(_a2a_app), methods=["POST"]))
    router.add_api_route(CARD_PATH, _agent_card, methods=["GET"], include_in_schema=False)

    @router.get("/api/v1/outside-agents/{name}/connect")
    async def outside_connect(name: str, ticket: str = "") -> HTMLResponse:
        if not ticket_ok(f"agent:{name}", ticket):
            return HTMLResponse(page("<h2>这个网址已经失效</h2><p>回去再说一次,会给你一个新的。</p>"))
        return HTMLResponse(
            page(
                f"<h2>让「{escape(name)}」能来找它做事?</h2><p>它能替你交代事情、看结果、叫停;危险的动作仍会先问你。</p>"
                f"<form method='post'><input type='hidden' name='ticket' value='{escape(ticket)}'>"
                "<button>允许,给它一把令牌</button></form>"
            )
        )

    @router.post("/api/v1/outside-agents/{name}/connect")
    async def outside_grant(name: str, request: Request) -> HTMLResponse:
        ticket = str((await request.form()).get("ticket") or "")
        if not ticket_ok(f"agent:{name}", ticket) or name != clean_name(name):
            return HTMLResponse(page("<h2>这个网址已经失效</h2>"), 403)
        spend_ticket(ticket)
        return HTMLResponse(page(_token_page(name, str(request.base_url).rstrip("/"))))

    return router
