"""要长期留的东西不写在 ``/tmp``:那里重启就清空,Windows 上连这个文件夹都没有。

真跑查出来的:保险库、账号、数据库、知识图谱四个节点默认都写在 ``/tmp``。现在跟着数据目录走;旧位置上已经有的继续用,不丢。
"""

from __future__ import annotations

import importlib
import json
import os

import pytest

STORES = {
    "nodes.Node_03_SecretVault.main": "secretvault.json",
    "nodes.Node_05_Auth.main": "auth_users.json",
    "nodes.Node_13_SQLite.main": "sqlite.db",
    "nodes.Node_103_KnowledgeGraph.main": "knowledge_graph.db",
}


@pytest.mark.parametrize("module, name", STORES.items())
def test_no_permanent_store_defaults_to_the_temp_folder_alone(module, name):
    source = open(module.replace(".", os.sep) + ".py", encoding="utf-8").read()
    assert f'data_path_or_legacy("{name}", "/tmp/' in source


def test_a_secret_is_saved_in_the_data_folder_and_read_back(tmp_path, monkeypatch):
    vault = importlib.import_module("nodes.Node_03_SecretVault.main")
    for key in ("SECRETVAULT_FILE", "SECRETVAULT_KEY_FILE", "SECRETVAULT_MASTER_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(vault, "data_path_or_legacy", lambda name, *_old: str(tmp_path / "data" / name))
    vault.SecretVault().set_secret("wifi", "abc")
    saved = json.loads((tmp_path / "data" / "secretvault.json").read_text(encoding="utf-8"))
    assert list(saved["secrets"]) == ["wifi"]
    assert vault.SecretVault().get_secret("wifi") == "abc", "重开一次还在"


def test_the_knowledge_graph_makes_its_own_folder(tmp_path):
    graph = importlib.import_module("nodes.Node_103_KnowledgeGraph.main")
    where = tmp_path / "还没有" / "g.db"
    graph.KnowledgeGraphDB(str(where))
    assert where.is_file()
