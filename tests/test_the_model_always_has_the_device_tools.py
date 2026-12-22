"""工具太多要裁时,看设备 / 让设备做事的那几个不许裁掉 —— 用真实工具表、中文请求核。"""

from __future__ import annotations

import pytest

from core.context_trim import slim_tools
from core.openclawd import OpenClawd

MUST_HAVE = {"devices__list", "devices__invoke", "devices__delegate", "devices__plan"}


def _names(tools):
    return {t["function"]["name"] for t in tools}


@pytest.fixture(scope="module")
def real_tools():
    tools = OpenClawd()._collect_tools()
    # 再垫一批词面上更像的,任何环境里都超过名额
    pad = [
        {"type": "function", "function": {"name": f"skill__pad_{i}", "description": "在手机上打开微信发一句话 关灯"}}
        for i in range(40)
    ]
    return pad + tools


@pytest.mark.parametrize(
    "ask", ["在手机上打开微信给小王发一句我晚点到", "帮我把客厅灯关了", "turn on my phone's flashlight"]
)
@pytest.mark.parametrize("local_brain", ["", "qwen3:8b"])
def test_device_tools_survive_the_cut(monkeypatch, real_tools, ask, local_brain):
    monkeypatch.setenv("OLLAMA_MODEL", local_brain)
    monkeypatch.delenv("GALAXY_TOOLS_JIT", raising=False)
    kept = slim_tools(real_tools, ask)
    assert len(kept) < len(real_tools)
    assert MUST_HAVE <= _names(kept)
