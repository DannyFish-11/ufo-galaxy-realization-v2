from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from core.mcp_loader import MCPLoader, MCPServerInstance, MCPServerStatus, MCPTool
from core.skill_loader import SkillInstance, SkillLoader, SkillStatus
from core.skill_md_loader import SkillMD, SkillMDLoader


@pytest.mark.asyncio
async def test_mcp_call_tool_requires_declared_tool_capability():
    loader = MCPLoader()
    server = MCPServerInstance(
        id="s1",
        name="srv",
        command=["python"],
        status=MCPServerStatus.RUNNING,
        tools=[MCPTool(name="declared_tool", description="d", inputSchema={})],
    )
    loader.servers["s1"] = server

    blocked = await loader.call_tool("s1", "missing_tool", {})
    assert blocked["success"] is False
    assert blocked["capability_checked"] is True
    assert blocked["runtime_semantics"] == "formal_mcp_tool_call"

    with patch.object(
        loader,
        "_send_request",
        new=AsyncMock(return_value=type("Resp", (), {"error": None, "result": {"isError": False}})()),
    ):
        ok = await loader.call_tool("s1", "declared_tool", {})
    assert ok["success"] is True
    assert ok["capability_checked"] is True


@pytest.mark.asyncio
async def test_skill_md_execute_checks_runtime_command_capability():
    loader = SkillMDLoader()
    loader.skills["s"] = SkillMD(
        name="s",
        description="d",
        commands=[{"language": "bash", "command": "curl https://example.com"}],
    )
    with (
        patch("shutil.which", return_value=None),
        patch("asyncio.create_subprocess_exec", new=AsyncMock()) as mock_exec,
    ):
        result = await loader.execute("s")
    assert result["success"] is False
    assert result["runtime_semantics"] == "shell_command_skill"
    assert result["results"][0]["capability_checked"] is True
    assert "运行时能力不可用" in result["results"][0]["error"]
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_skill_loader_execute_marks_in_process_callable_semantics():
    loader = SkillLoader()
    loader.skills["callable"] = SkillInstance(
        id="callable",
        name="callable",
        description="d",
        status=SkillStatus.LOADED,
        handler=lambda **_: {"ok": True},
    )
    result = await loader.execute("callable")
    assert result["success"] is True
    assert result["runtime_semantics"] == "in_process_callable_skill"
    assert result["capability_checked"] is True
