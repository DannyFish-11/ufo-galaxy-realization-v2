"""本地模型读过的不用再读:窗口大小不变、满了一次收一半、开头变了趁空先读。"""

import asyncio
import os

import pytest

from core import derived_env, local_window


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for name in ("_sizes", "_scale", "_read"):
        monkeypatch.setattr(local_window, name, {})
    monkeypatch.setattr(local_window, "_starts", type(local_window._starts)())
    monkeypatch.setattr(local_window, "_reading", None)
    monkeypatch.setattr(derived_env, "_ORIGINAL", {})
    monkeypatch.setattr(derived_env, "_EXPORTED", {})
    before = os.environ.get(local_window.ENV)
    monkeypatch.delenv(local_window.ENV, raising=False)
    yield
    if before is None:
        os.environ.pop(local_window.ENV, None)
    else:
        os.environ[local_window.ENV] = before


def _budget(monkeypatch, *numbers):
    from core.compute_scheduler import get_compute_scheduler

    left = list(numbers)
    monkeypatch.setattr(
        type(get_compute_scheduler()), "context_budget_for", lambda self, tag, *a, **k: (left.pop(0), "测试")
    )


def test_the_window_is_decided_once_even_when_the_estimate_drifts(monkeypatch):
    _budget(monkeypatch, 15264, 15300, 2048)
    assert [local_window.size_for("m") for _ in range(3)] == [15264] * 3
    assert os.environ[local_window.ENV] == "15264", "节点是另外的进程,要跟着用同一个数"
    assert derived_env.value_to_save(local_window.ENV, "15264") == "", "算出来的数不能存成人配的"


def test_the_8192_we_used_to_write_into_env_is_not_a_choice(monkeypatch):
    monkeypatch.setenv(local_window.ENV, "8192")
    _budget(monkeypatch, 15264)
    assert local_window.size_for("m") == 15264


@pytest.mark.parametrize("raw,size", [("0", 0), ("32000", 32000)])
def test_what_a_person_wrote_is_kept(monkeypatch, raw, size):
    monkeypatch.setenv(local_window.ENV, raw)
    assert local_window.size_for("m") == size


def test_never_smaller_than_the_standing_part_needs(monkeypatch):
    _budget(monkeypatch, 2048)
    assert local_window.size_for("m") == local_window.SMALLEST


def _talk(n):
    said = [{"role": "system", "content": "你是谁" * 100}]
    for i in range(n):
        said += [{"role": "user", "content": f"第{i}句" + "话" * 200}, {"role": "assistant", "content": f"答{i}" * 60}]
    return said


def test_a_full_window_keeps_the_same_opening_for_many_turns():
    openings = []
    for n in range(4, 40):
        messages = _talk(n) + [{"role": "user", "content": f"第{n}句" + "话" * 200 + "\n此刻"}]
        kept, room = local_window.fit("m", messages, None, 8192)
        assert kept[0] == messages[0] and kept[-1] == messages[-1]
        assert kept[1]["role"] == "user", "不能从回答的半截开始"
        assert room > 8192 // 8
        openings.append(kept[1]["content"][:5])
    changes = sum(a != b for a, b in zip(openings, openings[1:]))
    assert 1 <= changes <= 5, f"36 轮里开头换了 {changes} 次"


def test_tool_results_of_this_turn_are_never_dropped():
    now = [{"role": "user", "content": "看看"}] + [{"role": "tool", "content": "结果" * 2000}] * 3
    kept, _ = local_window.fit("m", _talk(10) + now, None, 8192)
    assert kept[-4:] == now


def test_a_short_talk_is_sent_as_it_is():
    messages = _talk(2) + [{"role": "user", "content": "好"}]
    assert local_window.fit("m", messages, None, 15264)[0] is messages


@pytest.mark.asyncio
async def test_warming_up_loads_the_same_window_the_talk_uses(monkeypatch):
    """预热带的窗口与说话时不一样的话,第一句话要把模型重装一遍。"""
    import httpx

    from core.local_brain_manager import LocalBrainManager

    _budget(monkeypatch, 15264)
    sent = []

    def answer(request):
        import json

        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(answer)))
    soon = []
    monkeypatch.setattr(local_window, "read_ahead_soon", lambda: soon.append(1))
    brain = LocalBrainManager.__new__(LocalBrainManager)
    brain.brain_model, brain.ollama_url = "m", "http://x:1"
    await brain._warm_up_ollama_model()
    assert sent[0]["options"]["num_ctx"] == local_window.size_for("m") == 15264
    assert sent[0]["keep_alive"] == local_window.keep_alive() == -1
    assert soon == [1]


@pytest.mark.asyncio
async def test_only_a_changed_opening_is_read_again_and_it_is_the_one_a_talk_sends(monkeypatch):
    from core import multi_llm_router, openclawd
    from core.agent import turn
    from core.llm_adapters import OllamaAdapter
    from core.llm_types import LLMResponse

    class Local(OllamaAdapter):
        def __init__(self):
            self.seen = []

        async def chat(self, messages, model, tools=None, **kw):
            self.seen.append((messages[0]["content"], kw["max_tokens"]))
            return LLMResponse("", "ollama", model)

    local = Local()

    class Router:
        adapters = {"ollama": local}

        def route(self, *_):
            return type("D", (), {"provider": "ollama", "model": "m"})()

        def _model_whose_tools_work(self, _p, model, _t):
            return model

        def _inject_identity_to_messages(self, messages):
            return messages

    monkeypatch.setattr(multi_llm_router, "get_llm_router", Router)
    monkeypatch.setattr(openclawd, "get_openclawd", lambda: type("C", (), {"_collect_tools": lambda self: []})())
    await local_window.read_ahead()
    await local_window.read_ahead()
    assert len(local.seen) == 1 and local.seen[0][1] == 1
    monkeypatch.setattr(turn, "standing_head", lambda: {"role": "system", "content": "刚记住一件事"})
    await local_window.read_ahead()
    assert [s for s, _ in local.seen][1:] == ["刚记住一件事"]

    Router.adapters = {"ollama": object()}  # 轮不到本地模型说话
    local_window._read.clear()
    await local_window.read_ahead()
    assert len(local.seen) == 2


def test_the_standing_head_is_what_a_turn_starts_with(monkeypatch):
    from core.agent import policy_loader, turn
    from core.cognitive import long_term_memory
    from core.session_memory_facade import NOTES_HEADING

    monkeypatch.setattr(
        long_term_memory, "get_long_term_memory", lambda: type("N", (), {"as_prompt": lambda s: "- 叫我小张"})()
    )
    context = [{"role": "system", "content": f"{NOTES_HEADING}\n- 叫我小张"}, {"role": "user", "content": "前一句"}]
    real = turn.build_turn(
        "你好",
        context,
        soul=policy_loader.get_soul(),
        agents_policy=policy_loader.get_agents(),
        user_policy=policy_loader.get_user(),
    )
    assert turn.standing_head() == real[0] and "小张" in real[0]["content"]


@pytest.mark.asyncio
async def test_looking_for_installed_tools_does_not_hold_the_loop(monkeypatch):
    import threading

    from core.multimodal.ingress_bus import MultimodalIngressBus

    bus = MultimodalIngressBus(tick_ms=5)
    where = []
    monkeypatch.setattr(bus, "_scan_toolchain", lambda: where.append(threading.current_thread()) or {"git": True})
    task = asyncio.create_task(bus.run())
    await asyncio.sleep(0.15)
    task.cancel()
    assert len(where) == 1 and where[0] is not threading.main_thread()
