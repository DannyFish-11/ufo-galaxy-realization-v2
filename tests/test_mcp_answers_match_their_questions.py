"""MCP 客户端:每个回答对上它自己的问题;远程服务器连得上、登录得了;断了自己接回来(core/mcp_connection.py)。

2026-12 接真的官方 everything 服务器查到:它握手完先发一条 ``tools/list_changed``,手写的客户端把那一行当成了
下一个问题的回答,之后每个回答都错开一位 —— 问 2+40,拿到的是上一句 echo 的结果,还标着成功。
这里全是真进程、真 HTTP、真登录跳转,没有打桩的协议。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import socket
import sys
import textwrap
import threading
import time
import urllib.request

import pytest

pytest.importorskip("mcp")

from mcp.server.mcpserver import Context  # noqa: E402

from core.mcp_loader import MCPLoader, MCPServerStatus  # noqa: E402

pytestmark = pytest.mark.timeout(90)


@pytest.fixture(autouse=True)
def _own_place(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)  # 工具清单的钉子写在当前目录的 runtime/ 下


def _text(res):
    assert res["success"], res
    return res["result"]["content"][0]["text"]


#: 握手完就发通知、两个问题攒着倒过来答、往 stderr 灌满一条管道、还反过来 ping 客户端
_AWKWARD = """
import json, sys
def send(o): sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
sys.stderr.write("x" * 200000 + "\\n"); sys.stderr.flush()
held, ponged = [], False
for line in sys.stdin:
    req = json.loads(line); m, rid, p = req.get("method"), req.get("id"), req.get("params") or {}
    if rid == "from-server" and "result" in req: ponged = True; continue
    if m == "initialize":
        send({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":"2024-11-05",
             "serverInfo":{"name":"awkward","version":"1"},"capabilities":{"tools":{"listChanged":True}}}})
    elif m == "notifications/initialized":
        send({"jsonrpc":"2.0","method":"notifications/tools/list_changed"})
        send({"jsonrpc":"2.0","id":"from-server","method":"ping"})
    elif m == "tools/list":
        page = 2 if p.get("cursor") else 1
        res = {"tools":[{"name":f"say{page}","description":"","inputSchema":{"type":"object"}}]}
        if page == 1: res["nextCursor"] = "2"
        send({"jsonrpc":"2.0","id":rid,"result":res})
    elif m == "tools/call":
        held.append((rid, p["arguments"]["n"]))
        if len(held) == 2:
            for r, n in reversed(held):
                send({"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info","data":"hi"}})
                send({"jsonrpc":"2.0","id":r,"result":{"content":[{"type":"text","text":f"{n} {ponged}"}]}})
            held = []
    elif rid is not None:
        send({"jsonrpc":"2.0","id":rid,"error":{"code":-32601,"message":"Method not found"}})
"""


def _script(tmp_path, code, name="srv.py"):
    path = tmp_path / name
    path.write_text(textwrap.dedent(code), encoding="utf-8")
    return [sys.executable, str(path)]


def test_answers_match_even_when_the_server_talks_in_between_and_answers_out_of_order(tmp_path):
    async def go():
        loader = MCPLoader()
        res = await loader.load("awkward", command=_script(tmp_path, _AWKWARD))
        assert res["success"], res
        server = loader.servers["awkward"]
        assert [t.name for t in server.tools] == ["say1", "say2"], "清单有第二页,要翻到底"
        one, two = await asyncio.gather(
            loader.call_tool("awkward", "say1", {"n": 1}), loader.call_tool("awkward", "say2", {"n": 2})
        )
        await loader.unload("awkward")
        return _text(one), _text(two)

    assert asyncio.run(go()) == ("1 True", "2 True"), "各回各的;服务器的 ping 也得应"


_GROWS = """
from mcp.server.mcpserver import Context, MCPServer
server = MCPServer("grows")
@server.tool()
def one() -> str: return "1"
@server.tool()
async def grow(ctx: Context) -> str:
    server.add_tool(lambda: "2", name="two", description="new")
    await ctx.notify_tools_changed()
    return "ok"
server.run()
"""


def test_a_tool_added_while_running_goes_through_the_pin_check(tmp_path, monkeypatch):
    """新协议(2026-07-28)的真服务器:先订阅、再收到"清单变了",重取的清单照样要过钉住比对。"""
    monkeypatch.setenv("GALAXY_MCP_PIN_MODE", "warn")

    async def go():
        loader = MCPLoader()
        assert (await loader.load("grows", command=_script(tmp_path, _GROWS)))["success"]
        server = loader.servers["grows"]
        assert server.protocol_version == "2026-07-28"
        await asyncio.sleep(0.3)
        _text(await loader.call_tool("grows", "grow", {}))
        for _ in range(50):
            await asyncio.sleep(0.1)
            if len(server.tools) == 3:
                break
        got = _text(await loader.call_tool("grows", "two", {}))
        await loader.unload("grows")
        return got

    assert asyncio.run(go()) == "2"


_DIES = """
import os
from mcp.server.mcpserver import MCPServer
server = MCPServer("dies")
@server.tool()
def die() -> str: os._exit(1)
@server.tool()
def pid() -> str: return str(os.getpid())
server.run()
"""


def test_a_server_that_dies_is_started_again_but_the_call_is_not_repeated(tmp_path):
    async def go():
        loader = MCPLoader()
        assert (await loader.load("dies", command=_script(tmp_path, _DIES)))["success"]
        before = _text(await loader.call_tool("dies", "pid", {}))
        lost = await loader.call_tool("dies", "die", {})
        after = _text(await loader.call_tool("dies", "pid", {}))
        await loader.unload("dies")
        return before, lost, after

    before, lost, after = asyncio.run(go())
    assert not lost["success"] and "已经重新连上" in lost["error"] and "没有替你重发" in lost["error"]
    assert before != after
    with pytest.raises(ProcessLookupError):
        os.kill(int(after), 0)


# ── 远程 ──────────────────────────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def _serving(app, port):
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 15
    while not server.started and time.monotonic() < until:
        time.sleep(0.05)
    try:
        yield
    finally:
        server.should_exit = True
        thread.join(10)


def _remote_app(port, seen=None, provider=None):
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
    from mcp.server.mcpserver import MCPServer

    base = f"http://127.0.0.1:{port}"
    auth = provider and AuthSettings(
        issuer_url=base,
        resource_server_url=f"{base}/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    server = MCPServer("remote", auth=auth or None, auth_server_provider=provider)

    @server.tool()
    def hello(ctx: Context) -> str:
        if seen is not None:
            seen.append(dict(ctx.headers or {}))
        return "你好"

    return server.streamable_http_app()


def test_a_remote_server_in_mcp_json_gets_its_headers_and_comes_back_after_an_outage(tmp_path, monkeypatch):
    port, seen = _free_port(), []
    monkeypatch.setenv("MY_KEY", "k-1")
    monkeypatch.setattr("core.mcp_loader.RETRY_S", 0)
    spec = {"url": f"http://127.0.0.1:{port}/mcp?key=s3cret", "headers": {"Authorization": "Bearer ${MY_KEY}"}}
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "mcp.json").write_text(json.dumps({"mcpServers": {"far": spec}}), encoding="utf-8")

    async def go():
        loader = MCPLoader()
        first = await loader.sync_user_config()
        assert first["errors"] and loader.servers["far"].offline_at, "开机时网还没通"
        with _serving(_remote_app(port, seen), port):
            await loader.sync_user_config()  # 下一句话来的时候会顺手看一眼
            assert loader.servers["far"].status is MCPServerStatus.RUNNING, loader.servers["far"].error
            assert _text(await loader.call_tool("far", "hello", {})) == "你好"
        down = await loader.call_tool("far", "hello", {})
        assert not down["success"]
        with _serving(_remote_app(port, seen), port):
            assert _text(await loader.call_tool("far", "hello", {})) == "你好", "网回来了,下一次照用"
            shown = loader.list_servers()[0]["url"]
            await loader.unload("far")
        return shown

    shown = asyncio.run(go())
    assert seen and all(h.get("authorization") == "Bearer k-1" for h in seen)
    assert "s3cret" not in shown


class _SignIn:
    """最小的真授权服务器:注册客户端、点"同意"、换令牌、续令牌。"""

    def __init__(self):
        self.clients, self.codes, self.access, self.refresh = {}, {}, {}, {}
        self.asked, self.life = 0, 3600

    async def get_client(self, client_id):
        return self.clients.get(client_id)

    async def register_client(self, info):
        self.clients[info.client_id] = info

    async def authorize(self, client, params):
        from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri

        self.asked += 1
        code = secrets.token_hex(20)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + 60,
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client, code):
        return self.codes.get(code)

    def _issue(self, client, scopes, resource):
        from mcp.server.auth.provider import AccessToken, RefreshToken
        from mcp.shared.auth import OAuthToken

        a, r = secrets.token_hex(16), secrets.token_hex(16)
        until = int(time.time()) + self.life
        self.access[a] = AccessToken(
            token=a, client_id=client.client_id, scopes=scopes, expires_at=until, resource=resource
        )
        self.refresh[r] = (RefreshToken(token=r, client_id=client.client_id, scopes=scopes), resource)
        return OAuthToken(access_token=a, refresh_token=r, expires_in=self.life, token_type="Bearer")

    async def exchange_authorization_code(self, client, code):
        del self.codes[code.code]
        return self._issue(client, code.scopes, code.resource)

    async def load_refresh_token(self, client, token):
        return self.refresh.get(token, (None, None))[0]

    async def exchange_refresh_token(self, client, token, scopes):
        return self._issue(client, scopes or [], self.refresh.pop(token.token)[1])

    async def load_access_token(self, token):
        found = self.access.get(token)
        return found if found and found.expires_at > time.time() else None

    async def revoke_token(self, token):
        self.access.pop(token.token, None)


def test_a_remote_server_that_wants_a_login_is_signed_in_once_in_the_browser(monkeypatch):
    port, provider = _free_port(), _SignIn()
    monkeypatch.setattr("webbrowser.open", lambda url: bool(urllib.request.urlopen(url, timeout=10).read()))

    async def connect():
        loader = MCPLoader()
        res = await loader.load("signed", url=f"http://127.0.0.1:{port}/mcp")
        said = _text(await loader.call_tool("signed", "hello", {})) if res["success"] else res
        await loader.unload("signed")
        return said

    with _serving(_remote_app(port, provider=provider), port):
        assert asyncio.run(connect()) == "你好"
        assert provider.asked == 1
        assert asyncio.run(connect()) == "你好"
        assert provider.asked == 1, "令牌存下来了,重启之后不用再登录"
        provider.access.clear()
        assert asyncio.run(connect()) == "你好"
        assert provider.asked == 1, "令牌过期用续期令牌换,不打扰人"
