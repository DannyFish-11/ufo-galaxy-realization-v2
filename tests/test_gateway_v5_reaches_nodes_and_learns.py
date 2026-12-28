"""网关 ``/api/v5/*`` 那几条真能做事。

真跑查出来的:它们去连 8100–8103,而节点平时不单独起进程、端口上没人听,于是学习、写代码、调试、推理一律「连不上」。
现在找节点走 ``core.node_peer``(没人听就在本进程里答),学习与统计用智能体自己的经验库。
"""

from __future__ import annotations

import asyncio

from core.rag_memory import RAGMemory
from galaxy_gateway import gateway_service as gw


def test_learning_goes_into_the_agents_own_experience(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    rag = RAGMemory()
    monkeypatch.setattr("core.rag_memory.get_rag_memory", lambda *a, **k: rag)
    before = rag.get_stats()["experiences_total"]
    out = asyncio.run(
        gw._learn_impl(
            gw.LearnFromExperienceRequest(
                command="打开记事本", context={}, actions=[], result={"ok": True}, success=True
            )
        )
    )
    assert out["success"] is True and out["experience_id"]
    assert rag.get_stats()["experiences_total"] == before + 1


def test_the_code_checks_answer_without_a_separate_process(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))

    async def go():
        client = gw.NodeClient(gw.NODE_SERVICES["debug"])
        try:
            return await client.post("/detect_errors", {"code": "def f(:\n  pass", "language": "python"})
        finally:
            await client.aclose()

    out = asyncio.run(go())
    assert out["success"] is True and out["error_count"] >= 1, out
