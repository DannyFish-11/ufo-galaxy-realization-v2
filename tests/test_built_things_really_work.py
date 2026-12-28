"""「建了但不好用」这一轮修的东西,逐条钉住:真的有人答、真的说了原因、真的醒着。"""

from __future__ import annotations

import asyncio
import base64

import httpx
import pytest

from core.node_invocation import NodeInvocationResult, why_failed
from core.node_peer import peer_client
from core.port_config import get_node_port


async def _ask(method: str, node: str, path: str, **kw):
    """像别的节点那样,按 http://localhost:端口 去找它。"""
    async with peer_client(timeout=30.0) as client:
        return await client.request(method, f"http://localhost:{get_node_port(node)}{path}", **kw)


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    for key in ("OPENAI_API_KEY", "SPEECH_PROVIDER"):
        monkeypatch.delenv(key, raising=False)


# ── 节点之间、核心找节点 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_node_without_its_own_process_still_answers():
    resp = await _ask("GET", "Node_23_Time", "/difference", params={"tz1": "Asia/Shanghai", "tz2": "UTC"})
    assert resp.status_code == 200 and resp.json()["difference_hours"] == -8


@pytest.mark.asyncio
async def test_a_port_that_is_no_node_is_still_refused():
    with pytest.raises(httpx.ConnectError):
        async with peer_client() as client:
            await client.get("http://localhost:9/x")


@pytest.mark.asyncio
async def test_starting_an_endless_job_answers_at_once():
    """「开始感知」的后台任务是个一直转的循环:回答要立刻到,循环要真的在转,还能停。"""
    started = await asyncio.wait_for(_ask("POST", "Node_109_ProactiveSensing", "/start"), 20)
    assert started.json() == {"status": "started"}
    assert (await _ask("POST", "Node_109_ProactiveSensing", "/start")).json() == {"status": "already_running"}
    assert (await _ask("POST", "Node_109_ProactiveSensing", "/stop")).json() == {"status": "stopped"}


# ── 没做成就要说没做成,还要说为什么 ─────────────────────────────────────────


@pytest.mark.parametrize(
    "answer, why",
    [
        ({"error": "只能在 Windows 上用"}, "只能在 Windows 上用"),
        ({"success": False, "message": "没连设备"}, "没连设备"),
        ({"success": True, "error": None}, None),
        ({"value": 1}, None),
    ],
)
def test_a_failure_is_told_with_its_reason(answer, why):
    assert why_failed(answer) == why
    told = NodeInvocationResult(
        success=True, node_id="n", action="a", request_id="r", trace_id="t", result={"success": True, "data": answer}
    )
    assert (told.success, told.error) == (why is None, why)


def test_a_failure_without_a_reason_shows_what_the_node_said():
    assert "task-7" in why_failed({"success": False, "id": "task-7"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "node, path",
    [
        ("Node_109_ProactiveSensing", "/events/no-such/acknowledge"),
        ("Node_111_ContextManager", "/contexts/no-such/switch"),
    ],
)
async def test_an_unknown_id_is_named(node, path):
    resp = await _ask("POST", node, path)
    assert resp.status_code == 404 and "no-such" in resp.text


# ── 听和说:没有云端 Key 就用本机的 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_speech_nodes_use_this_computer_when_there_is_no_key(monkeypatch):
    from core import modality_bridge

    monkeypatch.setattr(modality_bridge, "transcribe_b64", lambda audio, *, mime, language: f"{language}:听到了")
    audio = base64.b64encode(b"RIFF").decode()
    first = await _ask(
        "POST", "Node_86_SpeechProcessor", "/transcribe", json={"audio_base64": audio, "language": "zh-CN"}
    )
    second = await _ask("POST", "Node_94_AudioAnalysis", "/transcribe", json={"audio_base64": audio})
    assert first.json()["text"] == second.json()["text"] == "zh:听到了"


# ── 手机镜头抽帧 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_phone_camera_frame_comes_from_the_endpoint_that_exists():
    from core.services.vision_sampler import _fetch_frame

    seen = {}

    def answer(request):
        seen["path"] = request.url.path
        return httpx.Response(200, json={"frame_data": "QUJD"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        assert await _fetch_frame(client, "phone", "http://localhost:8095") == "QUJD"
    from core.node_route_bridge import node_host

    assert seen["path"] in {r.path for r in node_host("Node_95_WebRTC_Receiver").app.routes}


# ── 总览页读的是活的状态 ─────────────────────────────────────────────────────


def test_overviews_show_the_state_of_the_last_request(monkeypatch):
    from core import desktop_presence_runtime as presence
    from core.continuum.types import ContinuumPhase, ContinuumState
    from core.desktop_existence_surface import DesktopExistenceSurfaceBuilder
    from core.panel_presence import build_presence_slice

    runtime = presence.DesktopPresenceRuntime()
    monkeypatch.setattr(presence, "_runtime_instance", runtime)
    assert build_presence_slice()["tri_state_phase"] == "silent"  # 还没有过请求
    runtime._last_continuum = ContinuumState(phase=ContinuumPhase.MANIFEST, presence_intensity=0.7).model_dump()
    assert build_presence_slice()["tri_state_phase"] == "manifest"
    assert build_presence_slice()["presence_intensity"] == pytest.approx(0.7)
    assert DesktopExistenceSurfaceBuilder()._read_continuum_posture().tri_state_phase == "manifest"


def test_the_other_overviews_read_without_falling_back():
    from core import operator_execution_observability_surface as execution
    from core.orchestration_review_surface import _assemble_recovery_review
    from core.task_result_canonical_truth_chain import get_incomplete_result_ledger

    assert _assemble_recovery_review()[1] is None
    assert execution._get_incomplete_result_count() == get_incomplete_result_ledger().count()
    assert execution._check_takeover_tracking_integration()["available"] is True


# ── 持续感知真的醒着 ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_perception_wired_before_there_is_a_loop_starts_once_there_is_one():
    from core.multimodal import ingest_runtime as rt

    rt.stop_ingest_bus()  # 同一进程里别的测试留下的那份先收掉
    await asyncio.to_thread(rt.start_ingest_bus)  # 建的时候没有事件循环,和开机时一样
    try:
        rt.start_ingest_bus()
        await asyncio.sleep(0.5)
        assert rt._ingest_bus._tick_count > 0
    finally:
        await asyncio.gather(*rt.stop_ingest_bus(), return_exceptions=True)


def test_the_same_thing_is_said_only_once_until_it_passes():
    from core.multimodal.ingress_bus import MultimodalIngressBus

    bus = MultimodalIngressBus()
    assert [bus._first_time("cpu", x) for x in (True, True, False, True)] == [True, False, False, True]


def test_a_node_remembered_from_the_last_run_still_works_after_a_restart():
    """上次登记过的节点重启后恢复成「离线」,调用被治理门一直拒;从没登记过的反而能用。"""
    from core.node_invocation_governance import evaluate_invocation_governance
    from core.nodes.node_fabric_registry import NodeArchitecturalClass, NodeFabricRegistry, NodeInfo

    def fresh():
        registry = object.__new__(NodeFabricRegistry)
        registry._initialized = False
        registry.__init__()
        return registry

    before = fresh()
    before.register(NodeInfo(node_id="Node_23_Time", architectural_class=NodeArchitecturalClass.CAPABILITY_NODE))
    after = fresh()
    after._state_path = before._state_path
    before.persist_durable_state()
    assert after.restore_durable_state() == 1
    assert evaluate_invocation_governance("Node_23_Time", registry=after).invocation_allowed

    after.heartbeat("Node_23_Time")
    after.get("Node_23_Time").last_heartbeat -= 120
    assert not evaluate_invocation_governance(
        "Node_23_Time", registry=after
    ).invocation_allowed, "这次报过活又断了的,照旧拦"


def test_looking_for_a_tool_hands_over_the_whole_group():
    """「改自己的代码」要一步步用好几个工具,只给前六个时最后那步(记录)总是拿不到。"""
    from core.agent.toolbox import Toolbox

    def tool(name, about):
        return {"type": "function", "function": {"name": name, "description": about, "parameters": {}}}

    steps = ["diagnose", "context", "plan", "apply", "validate", "record", "status"]
    box = Toolbox([tool(f"engineer__{n}", "a step") for n in steps] + [tool("devices__invite", "invite a device")])
    found = [t["name"] for t in box.find("改自己的代码")["result"]["tools"]]
    assert {f"engineer__{n}" for n in steps} <= set(found)


def test_a_patch_that_was_never_written_is_not_called_verified(tmp_path, monkeypatch):
    """补丁没落到文件里,拿一条本来就能过的测试去验,以前照样判「已验证」并记进知识库。"""
    from core import engineering_verification as ev
    from core.self_improvement import SelfHealingLoop

    monkeypatch.setattr(ev, "REPO_ROOT", tmp_path)
    target = tmp_path / "a.txt"
    target.write_text("one\ntwo\n", encoding="utf-8")
    patch = "--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n one\n-two\n+three\n"

    loop = SelfHealingLoop()
    pid = loop.submit_diagnosis("two 该是 three").proposal_id
    loop.attach_context(pid, {})
    loop.plan_patch(pid, patch, ["a.txt"])
    loop.apply_patch(pid)
    out = loop.validate(pid, command="pytest tests/test_x.py -q")
    assert not out["success"] and "还没写进文件" in out["error"]
    assert not loop.record_outcome(pid)["success"], "没验过就不能记成结果"

    target.write_text("one\nthree\n", encoding="utf-8")
    assert not ev.not_written_yet(patch)


async def test_every_github_tool_offered_to_the_model_can_be_called(monkeypatch):
    """``github__ingest`` / ``github__context`` 列给了模型,真正派发的那份代码却不认识。"""
    from core import github_installer as gi
    from core.capabilities.canonical_dispatcher import get_canonical_dispatcher
    from core.openclawd import _GITHUB_BUILTIN_TOOLS

    monkeypatch.setattr(gi, "_fetch_repo_metadata_api", lambda *_a: {})
    monkeypatch.setattr(gi, "_fetch_file_content_api", lambda *_a: None)
    for tool in _GITHUB_BUILTIN_TOOLS:
        name = tool["function"]["name"]
        args = {"url": "https://github.com/a/b", "name": "nope", "dry_run": True}
        out = await get_canonical_dispatcher()._dispatch_github(name, args)
        assert "Unknown github action" not in str(out.error), name
        if name in ("github__ingest", "github__context"):
            assert not out.success and "没读到" in out.error, "什么都没读到不能算成功"
