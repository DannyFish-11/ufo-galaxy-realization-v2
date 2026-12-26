"""启动登记两百来个能力只落盘一次;问一句「记忆开着没有」不去载向量模型。"""

import json

import core.memory.unified as unified
import core.network_graph_runtime as graph


def test_loading_the_saved_list_registers_nothing(tmp_path, monkeypatch):
    from core.capability_manager import CapabilityManager

    names = [f"cap_{i}_{tmp_path.name}" for i in range(20)]
    caps = [{"name": n, "description": n, "node_id": n, "node_name": n, "category": "x"} for n in names]
    (tmp_path / "capabilities.json").write_text(json.dumps({"capabilities": caps}), encoding="utf-8")
    writes = []
    monkeypatch.setattr(CapabilityManager, "_instance", None)  # 进程里只有一个,测试里另起一个
    monkeypatch.setattr(graph, "write_json_atomically", lambda path, payload: writes.append(path))
    manager = CapabilityManager(config_dir=tmp_path)
    assert set(names) <= set(manager.capabilities)
    assert writes == []
    from core.agent.capability_registry import CapabilityRegistry

    # 上次存盘的清单不是现在的能力;搬进主表会让每个节点以「不可用」多占一条
    assert not [n for n in names if CapabilityRegistry.get_instance().get(n)]


def test_asking_whether_memory_is_on_does_not_build_it(monkeypatch):
    monkeypatch.setattr(unified, "_instance", None)
    monkeypatch.setattr(unified, "_build", lambda: (_ for _ in ()).throw(AssertionError("不该在这里载模型")))
    monkeypatch.delenv("GALAXY_MEMORY_BACKENDS", raising=False)
    assert unified.memory_enabled()


def test_memory_that_is_switched_off_says_so(monkeypatch):
    monkeypatch.setattr(unified, "_instance", None)
    monkeypatch.setenv("GALAXY_MEMORY_BACKENDS", "none")
    assert not unified.memory_enabled()
