"""起来了却没接上的 MCP 服务端:如实记成没起来,进程停掉、收掉,不留僵尸(``core/mcp_connection.py``)。

第 18 轮全接口扫描之后,后端底下挂着 8 个 ``npm exec @model…`` 僵尸:握手没回结果照样记成「在跑」,进程撒手不管;
重载时也是直接换掉上一个,没停。
"""

from __future__ import annotations

import asyncio
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="看 /proc 判僵尸")


def _state(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as f:
            return next((ln.split()[1] for ln in f if ln.startswith("State:")), "")
    except FileNotFoundError:
        return "gone"


def _server(tmp_path, *, answers: bool) -> list:
    """一台把自己的进程号写下来的服务器;``answers=False`` 的那台起来了、什么都不答。"""
    note = tmp_path / "pids"
    body = "import os, sys, time\n" f"open({str(note)!r}, 'a').write(f'{{os.getpid()}}\\n')\n"
    body += "from mcp.server.mcpserver import MCPServer\nMCPServer('t').run()\n" if answers else "time.sleep(60)\n"
    path = tmp_path / "srv.py"
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def _pids(tmp_path) -> list:
    return [int(x) for x in (tmp_path / "pids").read_text().split()]


@pytest.fixture(autouse=True)
def _own_place(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_a_server_that_does_not_answer_the_handshake_is_not_running_and_is_reaped(tmp_path, monkeypatch):
    from core import mcp_connection
    from core.mcp_loader import MCPLoader, MCPServerStatus

    monkeypatch.setattr(mcp_connection, "CONNECT_S", 2.0)
    loader = MCPLoader()
    res = asyncio.run(loader.load("t", command=_server(tmp_path, answers=False)))
    server = loader.servers["t"]
    assert res["success"] is False and server.status is MCPServerStatus.ERROR, "握手没回结果不是「在跑」"
    assert "握手" in server.error and server.connection is None
    assert [_state(p) for p in _pids(tmp_path)] == ["gone"], "进程要停掉并收掉(不是 Z 僵尸、也不是还活着)"


def test_restarting_stops_the_previous_process(tmp_path):
    from core.mcp_loader import MCPLoader

    async def main():
        loader = MCPLoader()
        assert (await loader.load("t", command=_server(tmp_path, answers=True)))["success"]
        assert await loader.start("t") is True
        first, second = _pids(tmp_path)
        assert _state(first) == "gone", "重载时上一个进程要停掉、收掉"
        await loader.stop("t")
        assert _state(second) == "gone" and loader.servers["t"].connection is None

    asyncio.run(main())


def test_deleting_a_server_that_is_still_starting_stops_it(tmp_path):
    from core.mcp_loader import MCPLoader

    async def main():
        loader = MCPLoader()
        loading = asyncio.create_task(loader.load("t", command=_server(tmp_path, answers=False)))
        while not (tmp_path / "pids").exists() or not _pids(tmp_path):
            await asyncio.sleep(0.05)
        await loader.unload("t")
        assert (await asyncio.wait_for(loading, 10))["success"] is False
        assert [_state(p) for p in _pids(tmp_path)] == ["gone"] and loader.servers == {}

    asyncio.run(main())


def test_a_server_that_exits_at_once_reports_why():
    from core.mcp_loader import MCPLoader

    loader = MCPLoader()
    command = [sys.executable, "-c", "import sys; sys.stderr.write('缺一个包'); sys.exit(3)"]
    res = asyncio.run(loader.load("t", command=command))
    assert res["success"] is False and "缺一个包" in res["error"]
