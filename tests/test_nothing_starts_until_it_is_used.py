"""没用到的不启动:本地主脑、torch、节点进程、8766 —— 各有一条判据,这里逐条钉。"""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

import core.local_brain_policy as policy
import core.model_catalog as mc
from core.multi_llm_router import MultiLLMRouter, ProviderConfig


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_STATE_FILE", tmp_path / "model_state.json", raising=False)
    for key in (*policy.CLOUD_KEY_ENV_VARS, policy.ENV, "OLLAMA_MODEL", "GALAXY_BOOT_NODES"):
        monkeypatch.delenv(key, raising=False)


def _wanted(gpu: bool = False, **kw) -> bool:
    return policy.local_brain_wanted(has_gpu=lambda: gpu, **kw)[0]


def test_a_cloud_only_laptop_does_not_get_a_local_model(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-one")
    assert _wanted(gpu=False) is False
    assert _wanted(gpu=True) is True


def test_without_a_cloud_key_the_local_model_is_the_only_brain(monkeypatch):
    assert _wanted(gpu=False) is True
    monkeypatch.setenv("OPENAI_API_KEY", "your_key_here")  # 占位串不算配了
    assert _wanted(gpu=False) is True


def test_what_the_person_said_wins(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-one")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3:8b")
    assert _wanted() is True
    monkeypatch.setenv(policy.ENV, "0")
    assert _wanted(gpu=True) is False
    monkeypatch.delenv("OLLAMA_MODEL")
    monkeypatch.setenv(policy.ENV, "1")
    assert _wanted() is True


def test_a_model_the_startup_picked_by_itself_is_not_a_choice(monkeypatch):
    """开机按硬件自动定的档位也写进同一份记录 —— 那不是人选的,不能让它从此每次都拉起来。"""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-one")
    mc.save_tier("A")
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    assert _wanted() is False
    mc.mark_chosen_on_purpose()
    mc.save_tier("B")  # 之后再写记录,「人选过」要留着
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    assert _wanted() is True


def _router() -> MultiLLMRouter:
    r = MultiLLMRouter.__new__(MultiLLMRouter)
    r.providers, r.adapters = {}, {}
    for name, kind in (("ollama", "local"), ("openai", "api")):
        cfg = ProviderConfig(
            name=name, api_key="k", base_url="http://x/v1", models=["m"], default_model="m", source_type=kind
        )
        cfg.status = "healthy"
        r.providers[name], r.adapters[name] = cfg, object()
    return r


@pytest.mark.parametrize("flag,first", [("0", "openai"), ("1", "ollama")])
def test_the_router_asks_the_cloud_first_when_local_is_not_wanted(monkeypatch, flag, first):
    from core.multi_llm_router import RoutingPurpose, TaskType

    monkeypatch.setenv(policy.ENV, flag)
    order = _router()._order_cloud_by_fit(["ollama", "openai"], next(iter(TaskType)), 0.3, RoutingPurpose.DIALOGUE)
    assert order[0] == first
    assert set(order) == {"ollama", "openai"}, "本地仍要留着兜底"


def test_asking_about_the_gpu_does_not_load_torch():
    code = (
        "import sys; import core.gpu_probe as g; g.nvidia_gpus = lambda: [];"
        "from core.hardware_compute_profiler import get_compute_profile_sync as p; p();"
        "from core.local_model_backends import list_available_backends as b; b();"
        "print('torch' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip().endswith("False"), out.stdout + out.stderr[-800:]


def test_no_node_process_is_started_at_boot(monkeypatch):
    from launcher.bootstrap import SystemConfig
    from launcher.node_startup import NodeSystemLauncher
    from launcher.service_manager import ServiceManager

    cfg = SystemConfig()
    assert cfg.enable_device_api is False
    nl = NodeSystemLauncher(ServiceManager(cfg), cfg)

    async def boom(*a, **k):
        raise AssertionError("启动时起了节点进程")

    monkeypatch.setattr(nl, "start_node", boom)

    async def go():
        try:
            return await nl.start_all()
        finally:
            nl._heartbeat_task.cancel()

    assert asyncio.run(go()) == {}
    assert nl.get_core_nodes(), "名单还在:用到时照样能起"


def test_a_node_works_without_its_process():
    """模型用节点走进程内执行器,所以不常驻不等于不能用。"""
    from core.node_tools import dispatch_nodes_tool

    out = asyncio.run(dispatch_nodes_tool("list", {}))
    assert "Node_23" in str(out) or "Time" in str(out)
