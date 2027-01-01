"""分工（所有者定的）：本地管交互，云端做事；设置里一个手动总闸「只用本地模型」。

判据只有一处（``core/local_brain_policy.py``），这里从几条真会走的路去碰它：选路、统一入口、组队、实时对话、听声音。
"""

from __future__ import annotations

import asyncio
import types

import pytest

import core.local_brain_policy as policy
from core.agent_team import TeamStrategy
from core.multi_llm_router import LLMResponse, MultiLLMRouter, ProviderConfig, TaskType

TALK = [TaskType.FAST_RESPONSE]
WORK = [t for t in TaskType if t not in TALK]


class _Brain:
    """假厂商：记下问过谁；``down`` 里的都答不了。"""

    def __init__(self, name, asked, down):
        self.name, self.asked, self.down = name, asked, down

    async def chat(self, *a, **kw):
        self.asked.append(self.name)
        if self.name in self.down:
            raise ConnectionError("network is unreachable")
        return LLMResponse(content=f"{self.name} 说", model="m", provider=self.name)


@pytest.fixture(autouse=True)
def _a_computer_where_local_is_wanted(monkeypatch):
    """有独立显卡、面板里也选过本地型号：以前就是这样的机器上，做事也全跑到本地去了。"""
    for key in (*policy.CLOUD_KEY_ENV_VARS, policy.ENV, policy.ENV_ONLY, "OLLAMA_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(policy, "_has_gpu", lambda: True)
    monkeypatch.setattr("core.model_catalog.chosen_on_purpose", lambda: True)


def _router(*names, down=()):
    r = MultiLLMRouter()
    r.providers, r.adapters, r.asked = {}, {}, []
    for name in names:
        local = name == "ollama"
        cfg = ProviderConfig(
            name=name,
            api_key="" if local else "k",
            base_url="http://127.0.0.1:11434" if local else f"https://{name}.invalid/v1",
            models=["m"],
            default_model="m",
            source_type="local" if local else "api",
        )
        r.providers[name], r.adapters[name] = cfg, _Brain(name, r.asked, down)
    return r


def _first(r, task):
    return r.route(task, complexity_score=0.8).provider


@pytest.mark.parametrize("task", WORK)
def test_work_goes_to_the_cloud_even_where_a_local_model_is_wanted(task):
    d = _router("ollama", "deepseek", "openai").route(task, complexity_score=0.8)
    assert d.provider in ("deepseek", "openai")
    assert not any(a.startswith("ollama") for a in d.alternatives), "云端都不行了也不悄悄换成本地小模型"


def test_talking_stays_here():
    from core.routing_tail import talking_aside

    r = _router("ollama", "deepseek")
    assert _first(r, TaskType.FAST_RESPONSE) == "ollama"
    token = talking_aside.set(True)
    try:
        assert _first(r, TaskType.GENERAL) == "ollama", "后台在做事、旁边跟他说话：也是交互"
    finally:
        talking_aside.reset(token)


@pytest.mark.parametrize("task", list(TaskType))
def test_without_a_cloud_the_local_model_does_everything(task):
    assert _first(_router("ollama"), task) == "ollama"


@pytest.mark.parametrize("task", list(TaskType))
def test_the_hand_switch_keeps_everything_here(task, monkeypatch):
    monkeypatch.setenv(policy.ENV_ONLY, "true")
    r = _router("ollama", "deepseek")
    assert _first(r, task) == "ollama"
    assert r.route(task, preferred_provider="deepseek").provider == "ollama", "点名要云端也不发出去"
    assert r.cloud_provider_names() == []


def test_a_server_of_his_own_at_home_counts_as_local(monkeypatch):
    r = _router("ollama", "mine", "deepseek")
    r.providers["mine"].base_url = "http://192.168.1.20:8000/v1"
    monkeypatch.setenv(policy.ENV_ONLY, "true")
    assert policy.who_answers(r.providers, r.providers, talk=False) == ["ollama", "mine"]


async def test_when_every_cloud_is_down_it_says_so_and_the_local_one_is_not_asked():
    r = _router("ollama", "deepseek", "openai", down=("deepseek", "openai"))
    out = await r.chat([{"role": "user", "content": "写个方案"}], task_type=TaskType.PLANNING)
    assert out.provider == "none" and "ollama" not in r.asked
    assert "deepseek" in out.content and "「只用本地模型」" in out.content, "说清是谁断了，再给他另一条路"


async def test_with_the_switch_on_and_no_local_model_it_does_not_talk_about_the_cloud(monkeypatch):
    monkeypatch.setenv(policy.ENV_ONLY, "true")
    r = _router("ollama", "deepseek", down=("ollama",))
    out = await r.chat([{"role": "user", "content": "写个方案"}], task_type=TaskType.PLANNING)
    assert r.asked and set(r.asked) == {"ollama"}
    assert out.provider == "none" and "本地模型这会儿用不了" in out.content and "deepseek" not in out.content


@pytest.mark.parametrize(
    "only,up",
    [("", "anthropic"), ("", "openai"), ("", "deepseek"), ("true", "ollama")],
)
async def test_the_shared_entrance_follows_the_same_rule(monkeypatch, only, up):
    """智能体主循环走的统一入口：按策略表逐家点名去问，一样要照分工来；断了的换下一家云端。"""
    from core.unified.llm_router import UnifiedLLMRouter
    from core.unified.models import LLMRequest

    monkeypatch.setenv(policy.ENV_ONLY, only)
    clouds = ("anthropic", "openai", "deepseek")
    r = _router("ollama", *clouds, down=[c for c in clouds if c != up])
    shared = UnifiedLLMRouter()
    monkeypatch.setattr(shared, "_backend", r)
    messages = [{"role": "user", "content": "写个方案"}]
    plain = await shared.chat(LLMRequest(messages=messages, task_type="planning"))
    tools = await shared.chat_with_tools(messages=messages, tools=None, task_type="planning")
    assert (plain.provider, tools.provider) == (up, up)


async def test_all_clouds_down_is_found_out_once_not_over_and_over(monkeypatch):
    from core.unified.llm_router import UnifiedLLMRouter

    r = _router("ollama", "anthropic", "openai", "deepseek", down=("anthropic", "openai", "deepseek"))
    shared = UnifiedLLMRouter()
    monkeypatch.setattr(shared, "_backend", r)
    out = await shared.chat_with_tools(messages=[{"role": "user", "content": "写个方案"}], task_type="planning")
    assert out.provider == "none" and "ollama" not in r.asked
    assert len(r.asked) == 3, r.asked


@pytest.mark.parametrize("tools", [False, True])
async def test_one_that_came_back_is_asked_again(monkeypatch, tools):
    """两家都断过；后一家已经恢复、但还没人再问过它。前一家又断时照样要问到它，没写在策略表里的那家也一样。"""
    from core.unified.llm_router import UnifiedLLMRouter
    from core.unified.models import LLMRequest

    for back in ("openai", "his_own"):
        r = _router("anthropic", "openai", "his_own", down=[n for n in ("anthropic", "openai") if n != back])
        r.providers[back].trouble = "连不上"
        shared = UnifiedLLMRouter()
        monkeypatch.setattr(shared, "_backend", r)
        # 点名先问断的那家：单独跑和跟别的测试一起跑，头一个问谁都一样
        monkeypatch.setattr(shared, "_get_provider_order", lambda *_a, **_k: (["anthropic", "openai"], None))
        messages = [{"role": "user", "content": "写个方案"}]
        if tools:
            out = await shared.chat_with_tools(messages=messages, task_type="planning")
        else:
            out = await shared.chat(LLMRequest(messages=messages, task_type="planning"))
        assert out.provider == back and len(r.asked) == len(set(r.asked)), r.asked


@pytest.mark.parametrize("strategy", [s.value for s in TeamStrategy])
@pytest.mark.parametrize("only,local", [("", False), ("true", True)])
def test_teams_follow_the_same_rule(monkeypatch, strategy, only, local):
    from core.agent_team import TeamManager

    monkeypatch.setenv(policy.ENV_ONLY, only)
    r = _router("ollama", "deepseek", "anthropic")
    team = asyncio.run(TeamManager(None, r).create_team(strategy, "把这件事做完", 0.8))
    assert team.members and all((m.provider == "ollama") == local for m in team.members), [
        (m.role_in_team, m.provider) for m in team.members
    ]


def test_the_switch_also_covers_live_talk_sound_and_pictures(monkeypatch):
    from core.audio_pipeline import AudioPipeline
    from core.vision_pipeline import VisionPipeline
    from core.voice_duplex_session import DuplexSessionConfig

    monkeypatch.setenv("GALAXY_REALTIME_PROVIDER", "qwen_realtime")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-real-one")
    there = DuplexSessionConfig.from_env()
    assert there is not None and "aliyuncs" in there.url, "平时选了哪家就是哪家"
    monkeypatch.setenv(policy.ENV_ONLY, "true")
    here = DuplexSessionConfig.from_env()
    assert here is None or "aliyuncs" not in str(here.url)

    ear = AudioPipeline({"gemini_api_key": "k", "openai_api_key": "k"})
    ear.local_audio_enabled = False
    sent = []
    monkeypatch.setattr(ear, "_call_gemini", lambda *a: sent.append("gemini"))
    monkeypatch.setattr(ear, "_call_openai", lambda *a: sent.append("openai"))
    assert not asyncio.run(ear.understand("AAAA"))["success"] and sent == []

    eye = VisionPipeline({"gemini_api_key": "k", "openrouter_api_key": "k"})
    assert all(b.local for b in eye.backends())


async def test_turning_it_on_in_the_settings_brings_the_local_model_up(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from core import local_brain_manager
    from core.routes import config as routes

    came_up = asyncio.Event()

    async def bring_up():
        came_up.set()

    monkeypatch.setattr(local_brain_manager, "bring_up_now", bring_up)
    monkeypatch.setattr(routes, "_write_env_file_with", lambda *a, **k: None)
    monkeypatch.setenv(policy.ENV_ONLY, "false")
    app = FastAPI()
    app.include_router(routes.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as http:
        rows = (await http.get("/api/config/bundles")).json()["bundles"]
        row = next(b for b in rows if b["key"] == "local_only")
        assert (row["name"], row["type"], row["value"]) == ("只用本地模型", "boolean", "false")
        said = await http.post("/api/config/bundles", json={"key": "local_only", "value": "true"})
        assert said.status_code == 200, said.text
        await asyncio.wait_for(came_up.wait(), 2)
        assert policy.local_only()
        came_up.clear()
        await http.post("/api/config/bundles", json={"key": "local_only", "value": "false"})
        await asyncio.sleep(0.05)
        assert not policy.local_only() and not came_up.is_set()


def test_deciding_whether_to_speak_up_is_talking(monkeypatch):
    """自己看一眼要不要开口：本地先来，不拿云端一遍遍看屏幕。"""
    from core import ambient_decider
    from core.routing_tail import is_talk

    seen = []

    async def look(self, *a, **k):
        seen.append(is_talk(TaskType.GENERAL))

    decider = next(c for c in vars(ambient_decider).values() if isinstance(c, type) and hasattr(c, "_decide"))
    monkeypatch.setattr(decider, "_decide", look)
    asyncio.run(decider.decide(types.SimpleNamespace(_decide=lambda *a, **k: look(None)), None))
    assert seen == [True] and not is_talk(TaskType.GENERAL)
