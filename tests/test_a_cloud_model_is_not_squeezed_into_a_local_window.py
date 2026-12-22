"""只配了云端密钥时,压缩阈值与油表不按「本机主脑」的 4096 算。"""

from __future__ import annotations

import types

import pytest

from core import cloud_context_window as ccw
from core.openclawd import OpenClawd


def _providers(monkeypatch, **providers):
    import core.multi_llm_router as mr

    monkeypatch.setattr(mr, "get_llm_router", lambda: types.SimpleNamespace(providers=providers))


def _cfg(local):
    from core.multi_llm_router import LOCAL_SOURCE_TYPES

    return types.SimpleNamespace(source_type=next(iter(LOCAL_SOURCE_TYPES)) if local else "direct")


@pytest.fixture(autouse=True)
def _no_local_brain(monkeypatch):
    monkeypatch.delenv("GALAXY_LLAMA_CTX", raising=False)
    monkeypatch.setattr("core.model_catalog.main_brain", lambda: "")


def test_cloud_only_gets_a_cloud_sized_window(monkeypatch):
    _providers(monkeypatch, openai=_cfg(local=False))
    assert ccw.cloud_only_window() == ccw.CLOUD_WINDOW
    gauge = OpenClawd()._fuel_gauge_suffix([{"role": "user", "content": "你好" * 500}])
    assert str(ccw.CLOUD_WINDOW) in gauge
    assert "溢出" not in gauge


def test_a_local_model_keeps_the_local_window(monkeypatch):
    _providers(monkeypatch, openai=_cfg(local=False), ollama=_cfg(local=True))
    assert ccw.cloud_only_window() == 0


def test_nothing_configured_keeps_the_old_path(monkeypatch):
    _providers(monkeypatch)
    assert ccw.cloud_only_window() == 0
