"""节点缺东西（设备 / Key / 命令）时照实说没执行 —— 不「模拟执行」再回 ``success: True``。

全面排查第 7 轮：ADB（没连手机）、OctoPrint（没配 Key）、GitHubFlow（没配 Token / 没配生成模型的 Key）都会模拟
一个成功；没有任何调用方读 ``mock`` 那一位，看的都是 ``success``。最糟的一处：配了 ``GITHUB_TOKEN`` 却没配
``GEMINI_API_KEY`` 时，「审查 PR」把一段写死的「✅ 代码审查通过……建议合并」当评论发到真的 PR 上。

模拟只在显式打开时才有（``USE_MOCK_DRIVERS=true``，启动器原样传给每个节点，见 ``nodes/common/mock_drivers.py``）。
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest
from fastapi import HTTPException

from nodes.common.mock_drivers import NotConfigured

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load(node: str):
    spec = importlib.util.spec_from_file_location(f"_{node}_main", REPO_ROOT / "nodes" / node / "main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def real_drivers(monkeypatch):
    monkeypatch.delenv("USE_MOCK_DRIVERS", raising=False)


def test_adb_without_a_phone_says_nothing_was_done(real_drivers):
    adb = _load("Node_33_ADB").ADBController("adb")
    out = asyncio.run(adb.execute("tap", {"x": 10, "y": 20}))
    assert out["success"] is False and "安卓设备" in out["error"]


def test_adb_without_the_adb_command_says_so(real_drivers):
    adb = _load("Node_33_ADB").ADBController("adb")
    adb.degrade_reason = "adb binary not found on this host"
    out = asyncio.run(adb.execute("tap", {"x": 10, "y": 20}))
    assert out["success"] is False and "adb binary not found" in out["error"]


def test_octoprint_without_a_key_does_not_start_a_print(real_drivers):
    printer = _load("Node_49_OctoPrint").OctoPrintController("http://localhost:5000", "")
    out = asyncio.run(printer.execute("print_start", {"filename": "a.gcode"}))
    assert out["success"] is False and "OCTOPRINT_API_KEY" in out["error"]


def test_github_without_a_token_does_not_hand_back_a_made_up_pr(real_drivers, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    mod = _load("Node_106_GitHubFlow")
    flow = mod.GitHubFlow()
    with pytest.raises(NotConfigured, match="GITHUB_TOKEN"):
        asyncio.run(flow.github.create_pull_request("o/r", "t", "b", "feature/x"))
    req = mod.CreatePRRequest(repo="o/r", title="t", head="feature/x")
    with pytest.raises(HTTPException) as caught:
        asyncio.run(mod.create_pr(req))
    assert caught.value.status_code == 503 and "GITHUB_TOKEN" in caught.value.detail


def test_a_pr_is_never_given_a_made_up_review(real_drivers, monkeypatch):
    """有 Token、没有生成模型的 Key：不能把一段写死的「审查通过，建议合并」发到真的 PR 上。"""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    flow = _load("Node_106_GitHubFlow").GitHubFlow(github_token="ghp_test")
    posted = []

    async def fake_request(method, endpoint, data=None):
        if method == "POST":
            posted.append((endpoint, data))
        return {"number": 7, "title": "改一下", "body": "说明"}

    monkeypatch.setattr(flow.github, "_request", fake_request)
    with pytest.raises(NotConfigured, match="GEMINI_API_KEY"):
        asyncio.run(flow.review_pull_request("o/r", 7))
    assert posted == [], f"发出去了: {posted}"


def test_deep_research_without_a_key_does_not_make_up_a_report(real_drivers, monkeypatch):
    """没配时此前编一份「检索学术论文 50+ 篇」的报告当成功交回。"""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("GALAXY_API_TOKEN", "t" * 20)
    mod = _load("Node_104_AgentCPM")
    monkeypatch.setattr(mod, "AGENTCPM_API_KEY", "")
    client = TestClient(mod.app, headers={"Authorization": "Bearer " + "t" * 20})
    for path, body in (
        ("/deep_search", {"query": "q"}),
        ("/stream_search", {"query": "q"}),
        ("/deep_research", {"topic": "q"}),
        ("/stream_research", {"topic": "q"}),
    ):
        out = client.post(path, json=body)
        assert out.status_code == 503 and "AGENTCPM_API_KEY" in out.text, path
    assert client.get("/tasks").json()["total"] == 0


@pytest.mark.parametrize("kind", ["IMAGE", "AUDIO", "VIDEO"])
def test_media_without_a_key_is_a_failure_and_leaves_no_file(real_drivers, monkeypatch, tmp_path, kind):
    """此前写一张占位图 / 一秒静音 / 一个写着文字的 .mp4,任务照报「已完成」。"""
    for key in ("IMAGE_GEN_API_KEY", "AUDIO_GEN_API_KEY", "OPENAI_API_KEY", "PIXVERSE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    mod = _load("Node_125_MediaGen")

    async def go():
        service = mod.MediaGenService(mod.MediaGenConfig(output_directory=str(tmp_path)))
        await service.start()
        task_id = await service.submit_task(mod.MediaType[kind], "一只猫")
        await asyncio.gather(*list(mod._BACKGROUND_TASKS))
        return service.get_status(task_id)

    out = asyncio.run(go())
    assert "没配" in str(out) and "已完成" not in str(out), out
    assert list(tmp_path.iterdir()) == []


def test_the_picture_comes_back_from_the_same_call(real_drivers, monkeypatch, tmp_path):
    """此前只回一个任务号,而按任务号查结果的入口不在能调的动作里 —— 做成了也拿不到。"""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("GALAXY_API_TOKEN", "t" * 20)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    mod = _load("Node_125_MediaGen")

    async def post(key, env_name, path, body):
        import httpx

        assert (key, path, body["prompt"]) == ("k", "images/generations", "一只猫")
        return httpx.Response(200, json={"data": [{"b64_json": "UE5H"}]})

    monkeypatch.setattr(mod, "_openai_post", post)
    with TestClient(mod.app, headers={"Authorization": "Bearer " + "t" * 20}) as client:
        mod._service.config.output_directory = str(tmp_path)
        out = client.post("/generate", json={"media_type": mod.MediaType.IMAGE.value, "prompt": "一只猫"}).json()
        assert out["status"] == "已完成" and Path(out["result_path"]).read_bytes() == b"PNG"
        assert client.get(f"/task/{out['task_id']}").json() == out


def test_video_uses_what_pixverse_really_returns(real_drivers, monkeypatch, tmp_path):
    """此前调的是适配器上没有的方法、读的是没有的键,配了 Key 也只会得到占位视频。"""
    from nodes.Node_125_MediaGen import pixverse_adapter

    made = tmp_path / "made.mp4"
    made.write_bytes(b"video")
    monkeypatch.setenv("PIXVERSE_API_KEY", "k")
    monkeypatch.setattr(
        pixverse_adapter.PixVerseAdapter,
        "generate_video",
        lambda self, prompt, duration: {"status": "COMPLETED", "local_path": str(made)},
    )
    mod = _load("Node_125_MediaGen")
    handler = mod.VideoHandler(mod.MediaGenConfig(output_directory=str(tmp_path)))
    path = Path(asyncio.run(handler.generate(mod.GenerationTask(media_type=mod.MediaType.VIDEO, prompt="猫"))))
    assert path.read_bytes() == b"video" and path.suffix == ".mp4"


def test_mocks_are_still_there_when_asked_for(monkeypatch):
    monkeypatch.setenv("USE_MOCK_DRIVERS", "true")
    out = asyncio.run(_load("Node_33_ADB").ADBController("adb").execute("tap", {"x": 1, "y": 1}))
    assert out["success"] is True and out["mock"] is True
