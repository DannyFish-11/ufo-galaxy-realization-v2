"""挂在消息总线上的执行端(worker):智能体用同一套设备工具找它,活经命令路由和任务派发器交到它手上。

此前两头都断着:主脑只认自己那个名字的派发,命令路由对执行端的目标回「not found」,智能体的设备名单里也没有它。
"""

from __future__ import annotations

import asyncio

import pytest

from core import nats_dispatch_bridge as bridge
from core.schemas.remote_execution import ExecutorTargetType

BOX = {
    "alive": True,
    "hostname": "nas",
    "platform": "linux",
    "cpu_cores": 4,
    "active_tasks": 1,
    "capabilities": [{"name": "run_code", "enabled": True}, {"name": "old_thing", "enabled": False}],
}


class _Brain:
    def __init__(self, topo):
        self._topo = topo

    def get_worker_topology(self):
        return self._topo


class _Router:
    """命令路由的替身:记下收到的信封,按设定的结果回。"""

    def __init__(self):
        self.envelopes = []
        self.reply = {
            "success": True,
            "worker_id": "box",
            "result": {"result": {"execution_output": {"stdout": "42\n", "exit_code": 0}}},
        }

    async def route_envelope(self, envelope):
        self.envelopes.append(envelope)
        return self.reply


@pytest.fixture()
def router(monkeypatch):
    from core.worker_runtime import get_worker_runtime

    r = _Router()
    own = get_worker_runtime().worker_id
    topo = {"box": BOX, "gone": {**BOX, "alive": False}, own: {**BOX}}
    monkeypatch.setattr("core.master_brain.get_master_brain", lambda: _Brain(topo))
    monkeypatch.setattr("core.command_router.get_command_router", lambda: r)
    return r


def _run(target, action="run_code", **params):
    return asyncio.run(bridge.run_on_worker(target, action, params))


def test_a_job_for_a_named_worker_goes_through_the_command_router(router):
    out = _run("worker:box", code="print(6*7)", timeout_s=5)
    assert out["success"] and out["stdout"] == "42\n" and out["device_id"] == "worker:box"
    [sent] = router.envelopes
    assert sent.executor_target_type == ExecutorTargetType.go_worker and sent.targets == ["box"]
    assert sent.tool_name == "run_code" and sent.args == {"code": "print(6*7)", "timeout_s": 5.0}
    assert sent.timeout > 5, "起容器、排队的时间不算进程序自己的时限"


def test_any_leaves_the_choice_to_the_task_dispatcher(router):
    assert _run("worker:any", code="1")["success"]
    assert router.envelopes[0].targets == ["any"]


def test_what_is_not_there_or_not_known_is_said_at_once_with_who_is_there(router):
    for target, action in (("worker:gone", "run_code"), ("worker:nobody", "run_code"), ("worker:box", "old_thing")):
        out = _run(target, action)
        assert not out["success"] and "worker:box(run_code)" in out["error"]
    assert not router.envelopes, "没人能做的活不派出去等超时"


def test_a_program_that_failed_is_not_a_success(router):
    router.reply = {
        "success": False,
        "worker_id": "box",
        "result": {"result": {"execution_output": {"stderr": "boom", "exit_code": 3}}},
    }
    out = _run("worker:box", code="exit(3)")
    assert not out["success"] and "3" in out["error"] and out["stderr"] == "boom"


def test_the_program_time_limit_is_capped_and_must_be_a_number(router):
    _run("worker:box", code="1", timeout_s=99999)
    assert router.envelopes[0].args["timeout_s"] == bridge.MAX_TIMEOUT_S
    assert "不是数" in _run("worker:box", code="1", timeout_s="很久")["error"]


def test_only_live_workers_are_listed_and_never_the_computer_itself(router):
    [card] = bridge.worker_cards()
    assert (card["device_id"], card["name"], card["running_now"]) == ("worker:box", "nas", 1)
    assert [a["action"] for a in card["actions"]] == ["run_code"]


def test_the_agents_device_tools_see_and_use_workers(router, monkeypatch, tmp_path):
    from core.device_onboarding import agent_tools

    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    listed = asyncio.run(agent_tools.dispatch_devices_tool("list", {}, session_id="s"))
    assert [w["device_id"] for w in listed["workers"]] == ["worker:box"]
    args = {"device_id": "worker:box", "action": "run_code", "params": {"code": "print(6*7)"}}
    assert asyncio.run(agent_tools.dispatch_devices_tool("invoke", args, session_id="s"))["stdout"] == "42\n"


def test_a_plan_may_mix_workers_in_and_they_do_not_queue_behind_each_other(router, monkeypatch, tmp_path):
    from core import device_queue
    from core.device_onboarding import agent_tools

    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    device_queue.reset_queues()
    now, peak = 0, 0

    async def slow(envelope):
        nonlocal now, peak
        now, peak = now + 1, max(peak, now + 1)
        await asyncio.sleep(0.1)
        now -= 1
        return router.reply

    router.route_envelope = slow
    steps = [
        {"id": i, "device_id": "worker:box", "action": "run_code", "params": {"code": "print(1)"}} for i in ("a", "b")
    ]
    out = asyncio.run(agent_tools.dispatch_devices_tool("plan", {"goal": "两件一起", "steps": steps}, session_id="s"))
    device_queue.reset_queues()
    assert out["success"], out
    assert peak == 2, "执行端自己决定同时做几件,不排「一台设备一件事」的队"


def test_no_task_dispatcher_means_no_workers(monkeypatch):
    monkeypatch.setattr("core.master_brain.get_master_brain", lambda: None)
    assert bridge.alive_workers() == {} and not bridge.is_worker("box")
    assert "devices__invite" in _run("worker:box")["error"]


def test_removing_a_worker_takes_back_its_access_and_its_pairing(monkeypatch, tmp_path):
    from core import nats_access, peer_trust

    left = []

    class _Leaves(_Brain):
        async def handle_worker_shutdown(self, shutdown):
            left.append(shutdown.worker_id)
            self._topo.clear()

    brain = _Leaves({"box": dict(BOX)})
    monkeypatch.setattr("core.master_brain.get_master_brain", lambda: brain)
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("core.nats_server.reload_config", lambda path: None)
    peer_trust.reset_peer_trust_book()
    nats_access.grant_worker("box")
    peer_trust.get_peer_trust_book().upsert("box", trust="trusted")
    assert asyncio.run(bridge.remove_worker("worker:box"))["success"]
    again = asyncio.run(bridge.remove_worker("worker:box"))
    peer_trust.reset_peer_trust_book()
    assert not again["success"] and "没有这个执行端" in again["error"]
    assert left == ["box"], "中心当场就知道它走了,下一件活不用等到心跳超时"
