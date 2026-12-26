"""同一个 MCP 客户端既要接住有握手的旧服务端,也要接住没有握手的 2026-07-28 服务端。

用**真的 stdio 子进程服务端**验证,不是 mock:旧的那个故意降级到 2024-11-05,客户端必须按它选的来;
新的那个对 ``initialize`` 回 ``-32601``,并且 ``_meta`` 少一个保留字段就拒。
"""

from __future__ import annotations

import asyncio
import sys
import textwrap

import pytest

# ── 真子进程服务端 ────────────────────────────────────────────────────────

_OLD_SERVER = """
import json, sys
def send(o):
    sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    try: req = json.loads(line)
    except Exception: continue
    m, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
    if m == "initialize":
        # 故意降级:客户端提议什么都回 2024-11-05
        send({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":"2024-11-05",
             "serverInfo":{"name":"fake-old","version":"1.0"},"capabilities":{"tools":{}}}})
    elif m == "tools/list":
        send({"jsonrpc":"2.0","id":rid,"result":{"tools":[
            {"name":"echo","description":"echo","inputSchema":{"type":"object"}},
            {"name":"__seen_meta__","description":json.dumps(params.get("_meta")),
             "inputSchema":{"type":"object"}}]}})
    elif m in ("resources/list","prompts/list"):
        send({"jsonrpc":"2.0","id":rid,"result":{m.split("/")[0]:[]}})
    elif rid is not None:
        send({"jsonrpc":"2.0","id":rid,"error":{"code":-32601,"message":"Method not found"}})
"""

_NEW_SERVER = """
import json, sys
PV="io.modelcontextprotocol/protocolVersion"
CC="io.modelcontextprotocol/clientCapabilities"
def send(o):
    sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    try: req = json.loads(line)
    except Exception: continue
    m, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
    if m == "initialize":
        # 2026-07-28 没有 initialize
        send({"jsonrpc":"2.0","id":rid,"error":{"code":-32601,"message":"Method not found"}}); continue
    meta = params.get("_meta") or {}
    missing = [k for k in (PV, CC) if k not in meta]
    if missing and rid is not None:
        # 严格:少一个保留字段就拒 —— 这样"注入了 _meta"才是被真校验过的
        send({"jsonrpc":"2.0","id":rid,"error":{"code":-32602,"message":"missing "+str(missing)}}); continue
    if m == "server/discover":
        send({"jsonrpc":"2.0","id":rid,"result":{"resultType":"complete","ttlMs":0,"cacheScope":"public",
             "supportedVersions":["2026-07-28"],"capabilities":{"tools":{}},
             "serverInfo":{"name":"fake-new","version":"1.0"}}})
    elif m == "tools/list":
        send({"jsonrpc":"2.0","id":rid,"result":{"resultType":"complete","ttlMs":0,"cacheScope":"public","tools":[
            {"name":"echo","description":"echo","inputSchema":{"type":"object"}},
            {"name":"__seen_version__","description":str(meta.get(PV)),
             "inputSchema":{"type":"object"}}]}})
    elif m in ("resources/list","prompts/list"):
        send({"jsonrpc":"2.0","id":rid,"result":{m.split("/")[0]:[]}})
    elif rid is not None:
        send({"jsonrpc":"2.0","id":rid,"error":{"code":-32601,"message":"Method not found"}})
"""


@pytest.fixture()
def servers(tmp_path, monkeypatch):
    old = tmp_path / "srv_old.py"
    new = tmp_path / "srv_new.py"
    old.write_text(textwrap.dedent(_OLD_SERVER), encoding="utf-8")
    new.write_text(textwrap.dedent(_NEW_SERVER), encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # 工具清单的钉子写在当前目录的 runtime/ 下
    return f"{sys.executable} {old}", f"{sys.executable} {new}"


async def _drive_loader(command: str, name: str):
    from core.mcp_loader import MCPLoader

    loader = MCPLoader()
    result = await loader.load(name, command=command)
    server_id = result.get("server_id", "")
    server = loader.servers.get(server_id)
    try:
        return (
            result.get("success", False),
            getattr(server, "protocol_version", ""),
            [t.name for t in getattr(server, "tools", [])],
        )
    finally:
        try:
            await loader.unload(server_id)
        except Exception:  # noqa: BLE001 — 卸载失败不该影响断言
            pass


@pytest.mark.timeout(90)
def test_loader_against_a_handshake_server_reads_back_the_downgrade(servers):
    old, _ = servers
    ok, version, tools = asyncio.run(_drive_loader(old, "old"))
    assert ok
    assert version == "2024-11-05"
    assert "echo" in tools


@pytest.mark.timeout(90)
def test_loader_against_a_handshakeless_server_still_works(servers):
    _, new = servers
    ok, version, tools = asyncio.run(_drive_loader(new, "new"))
    assert ok
    assert version == "2026-07-28"
    assert "echo" in tools, "被 _meta 严格校验拒了"
