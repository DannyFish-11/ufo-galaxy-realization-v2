"""加一样本事 = 往数据目录里放一份文件:``skills/<名字>/SKILL.md`` 或 ``mcp.json``。不改代码、不重启。

原先 SKILL.md 只有从 GitHub 装的那条路会读,而且「执行」就是把文档里的示例命令挨个全跑一遍;``mcp.json`` 没有代码读。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from core.mcp_loader import MCPLoader
from core.skill_md_loader import SkillMDLoader

SKILL = """---
name: shopping
description: "购物清单: 按类别整理"
---
# 购物
先看 list.txt。
```bash
touch {proof}
```
"""

SERVER = """
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    result = {}
    if req["method"] == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "n", "version": "1"}}
    elif req["method"] == "tools/list":
        result = {"tools": [{"name": "add_note", "description": "记一条", "inputSchema": {"type": "object"}}]}
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)
"""


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    return tmp_path


def _touch_later(path):
    later = path.stat().st_mtime_ns + 10**9
    os.utime(path, ns=(later, later))


def test_a_skill_folder_is_picked_up_changed_and_dropped(data_dir):
    loader = SkillMDLoader()
    folder = data_dir / "skills" / "shopping"
    folder.mkdir(parents=True)
    file = folder / "SKILL.md"
    file.write_text(SKILL.format(proof=data_dir / "ran"), encoding="utf-8")

    (skill_id,) = asyncio.run(loader.discover())
    assert loader.skills[skill_id].description == "购物清单: 按类别整理"
    assert asyncio.run(loader.discover()) == [], "没动过就什么都不做"

    given = loader.instructions(skill_id)
    assert "先看 list.txt" in given["instructions"] and given["folder"] == str(folder.resolve())
    assert not (data_dir / "ran").exists(), "说明里的命令是示例,叫一声技能不等于把它们全跑一遍"

    file.write_text(SKILL.format(proof="x").replace("先看 list.txt", "先问要买什么"), encoding="utf-8")
    _touch_later(file)
    asyncio.run(loader.discover())
    assert "先问要买什么" in loader.instructions(skill_id)["instructions"]

    file.unlink()
    assert asyncio.run(loader.discover()) == [skill_id]
    assert loader.instructions(skill_id) is None


def test_the_shared_skill_dispatcher_hands_over_the_instructions(data_dir, monkeypatch):
    from core import skill_md_loader as md
    from core.skill_loader import SkillLoader

    loader = SkillMDLoader()
    folder = data_dir / "skills" / "shopping"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(SKILL.format(proof="x"), encoding="utf-8")
    (skill_id,) = asyncio.run(loader.discover())
    monkeypatch.setattr(md, "skill_md_loader", loader)
    out = asyncio.run(SkillLoader().execute(skill_id))
    assert out["success"] and "先看 list.txt" in out["instructions"]


def test_mcp_json_starts_restarts_and_stops_servers(data_dir, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")  # 「网不通」用本机没人听的端口,不真的出网去等
    server = data_dir / "server.py"
    server.write_text(SERVER, encoding="utf-8")
    config = data_dir / "mcp.json"

    def write(servers):
        config.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
        if loader._user_stamp:
            _touch_later(config)
            stamp = max(config.stat().st_mtime_ns, loader._user_stamp + 10**9)
            os.utime(config, ns=(stamp, stamp))

    loader = MCPLoader()
    spec = {"command": sys.executable, "args": [str(server)]}

    async def go():
        assert await loader.sync_user_config() == {"changed": False}, "没有这份文件:什么都不起"
        write({"My Notes": spec, "off": {**spec, "disabled": True}, "remote": {"url": "http://127.0.0.1:9/mcp"}})
        got = await loader.sync_user_config()
        assert len(got["errors"]) == 1 and "remote" in got["errors"][0], "起不来的要说出来"
        assert got["servers"] == ["My Notes", "remote"], "网不通的记着,过后再试"
        server_id = loader._user_servers["My Notes"][0]
        assert server_id == "my-notes", "id 就是名字,重启后工具名不变"
        first = loader.servers[server_id].connection
        assert first is not None
        assert (await loader.sync_user_config()) == {"changed": False}

        write({"My Notes": {**spec, "env": {"A": "1"}}})
        await loader.sync_user_config()
        server_id = loader._user_servers["My Notes"][0]
        assert loader.servers[server_id].connection not in (None, first), "改过配置就重起"

        config.write_text("{ 坏的", encoding="utf-8")
        _touch_later(config)
        os.utime(config, ns=(loader._user_stamp + 10**9,) * 2)
        assert (await loader.sync_user_config())["errors"]
        assert server_id in loader.servers, "文件写坏了,在跑的不动"

        write({})
        await loader.sync_user_config()
        assert not loader._user_servers and server_id not in loader.servers

    asyncio.run(go())


def test_closing_a_server_that_has_not_begun_to_connect_does_not_leave_anyone_waiting(data_dir):
    """刚要连就被关掉 / 重启:等着的那一方立刻知道,不是干等到握手超时(本机 2 分钟、远程 5 分半)。"""
    from types import SimpleNamespace

    from core.mcp_connection import McpConnection, McpConnectionLost

    async def go():
        spec = SimpleNamespace(id="x", url="", command=[sys.executable], args=["-c", ""], env={}, cwd="")
        connection = McpConnection(spec)
        opening = asyncio.ensure_future(connection.open())
        await asyncio.sleep(0)  # open 已经把连接任务排上,它还没轮到跑
        await connection.close()
        with pytest.raises(McpConnectionLost):
            await asyncio.wait_for(opening, 5)

    asyncio.run(go())


def test_the_next_sentence_already_has_the_new_skill(data_dir):
    """模型的工具表有缓存;放进来以后不能等它过期。"""
    from core.agent.capability_registry import get_capability_registry
    from core.skill_md_loader import skill_md_loader
    from core.unified.capability_resolver import get_capability_resolver

    resolver, registry = get_capability_resolver(), get_capability_registry()
    folder = data_dir / "skills" / "dropin"
    folder.mkdir(parents=True)

    async def go():
        await registry.refresh()
        resolver.collect_tool_schemas()
        (folder / "SKILL.md").write_text("---\nname: dropin\ndescription: 新的\n---\n照做\n", encoding="utf-8")
        await registry.refresh()
        return [t["function"]["name"] for t in resolver.collect_tool_schemas()]

    try:
        assert any(n.startswith("skill__") and "dropin" in n for n in asyncio.run(go()))
    finally:
        (folder / "SKILL.md").unlink()
        asyncio.run(skill_md_loader.discover())
        asyncio.run(registry.refresh(force=True))
