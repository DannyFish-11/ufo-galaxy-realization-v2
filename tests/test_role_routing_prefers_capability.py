"""角色派活:做事的角色配了云端就都走云端,没配就都由本地做(所有者 2026-12-27 定的分工,2027-01-01 重申)。

* 本地能力档由推理位上真正选中的型号决定(只剩本地时,型号强弱仍影响怎么选);
* 有云端:派活、产出、把关都在云端,不看本地放着多大的模型;
* 没云端 / 开了「只用本地模型」:都由本地做。
"""

from __future__ import annotations

import pytest

import core.model_catalog as mc
from core.multi_llm_router import MultiLLMRouter, ProviderConfig, is_local_provider

LOCAL_ROLES = ("executor", "worker", "researcher")
OUTPUT_ROLES = ("coder", "writer")
GATEKEEPER_ROLES = ("critic", "reviewer", "reasoner", "coordinator", "planner", "analyst")


@pytest.fixture(autouse=True)
def _isolated_tier_state(tmp_path, monkeypatch):
    """把档位状态隔到临时目录 —— **不碰工作区里那份真文件**。

    ``save_tier()`` 会写 ``runtime/model_state.json``（真文件，全会话共享）。
    只在 teardown 里"存旧值再写回"是不够的：中途崩了、或断言失败提前退出，
    残留就留在盘上，后面所有读档位的用例都会跟着错，而症状指不到这里。
    本轮开发时正是这么栽过一次 —— 一个临时脚本把档位落成 C，
    ``test_clone_to_running_dual_brain`` 与 ``test_reasoning_slot_stays_resident``
    一起变红，看起来像路由改动的回归，其实一行代码都没关系。
    """
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    # 这里问的是「要本地模型的机器上,谁做谁审」;要不要本地由 core/local_brain_policy.py 定,另有测试
    monkeypatch.setenv("GALAXY_LOCAL_BRAIN", "1")
    monkeypatch.setattr(mc, "_STATE_FILE", tmp_path / "model_state.json", raising=False)
    yield


def _router(*, with_cloud: bool) -> MultiLLMRouter:
    """只装 provider 表的最小路由器 —— 不触网、不加载任何模型。"""
    r = MultiLLMRouter.__new__(MultiLLMRouter)
    r.providers, r.adapters = {}, {}

    def add(name: str, source_type: str, models: list) -> None:
        cfg = ProviderConfig(
            name=name,
            api_key="k" if source_type == "api" else "",
            base_url="http://x/v1",
            models=models,
            default_model=models[0],
            source_type=source_type,
        )
        cfg.status = "healthy"
        r.providers[name] = cfg
        r.adapters[name] = object()

    add("ollama", "local", ["local-tag"])
    if with_cloud:
        add("anthropic", "api", ["claude-sonnet-5"])
        add("openai", "api", ["gpt-5.6"])
    return r


def _side(r: MultiLLMRouter, role: str) -> str:
    d = r.select_brain_for_role(role, complexity_score=0.5)
    return "local" if is_local_provider(d.provider, r.providers.get(d.provider)) else "cloud"


# ---------------------------------------------------------------------------
# A. 本地能力档按实际装的东西算
# ---------------------------------------------------------------------------


class TestGroupALocalTierIsDerived:
    @pytest.mark.parametrize("tier,expected", [("A", 1), ("B", 2), ("D", 2), ("C", 3)])
    def test_a01_tier_follows_the_reasoning_slot(self, tier: str, expected: int) -> None:
        """阈值按目录里真实存在的型号定：35B→3，9B/12B→2，e2b/e4b→1(文件再大也是轻量)。"""
        assert mc.local_reasoning_quality_tier(tier) == expected

    def test_a01b_a_big_file_is_not_a_big_brain(self, monkeypatch) -> None:
        """E4B 的文件(9.6 GB)比 12B 和 9B 的都大 —— 比能力看参数量。"""
        from core.local_brain_manager import LocalBrainManager

        have = ["gemma4:e2b", "gemma4:e4b", "gemma4:12b"]
        assert [mc.params_b(t) for t in have + ["openbmb/minicpm-o4.5", "qwen3.6:35b-a3b", "x"]] == [2, 4, 12, 9, 35, 0]
        brain = LocalBrainManager.__new__(LocalBrainManager)
        brain.available_models = have
        assert brain._largest_available_model() == "gemma4:12b"
        assert brain._smallest_available_model() == "gemma4:e2b"

    def test_a02_same_provider_different_answer(self) -> None:
        """同一个 provider 名字，装什么就判什么 —— 这正是"不写死"的意思。"""
        from core.multi_llm_router import _provider_quality_tier

        mc.save_tier("A")
        weak = _provider_quality_tier("ollama")
        mc.save_tier("C")
        strong = _provider_quality_tier("ollama")
        assert (weak, strong) == (1, 3)

    def test_a03_explicit_env_override_still_wins(self, monkeypatch) -> None:
        """人比推断更权威。"""
        from core.multi_llm_router import _provider_quality_tier

        mc.save_tier("C")
        monkeypatch.setenv("GALAXY_QUALITY_TIER_OLLAMA", "1")
        assert _provider_quality_tier("ollama") == 1

    def test_a04_cloud_tiers_untouched(self) -> None:
        from core.multi_llm_router import _provider_quality_tier

        assert _provider_quality_tier("anthropic") == 3
        assert _provider_quality_tier("groq") == 2

    def test_a05_unknown_tier_is_conservative(self) -> None:
        """不知道就别高估 —— 高估会把活派给一个可能带不动的本地模型。"""
        assert mc.local_reasoning_quality_tier("ZZZ") == 1


# ---------------------------------------------------------------------------
# B. 有云端:做事都走云端
# ---------------------------------------------------------------------------


class TestGroupBWorkGoesToTheCloud:
    @pytest.mark.parametrize("role", LOCAL_ROLES + OUTPUT_ROLES + GATEKEEPER_ROLES + ("no_such_role",))
    @pytest.mark.parametrize("tier", ["A", "C"])
    def test_b01_every_role_goes_cloud_however_strong_the_local_one_is(self, role: str, tier: str) -> None:
        mc.save_tier(tier)
        assert _side(_router(with_cloud=True), role) == "cloud"


# ---------------------------------------------------------------------------
# D. 纯本地方案照跑
# ---------------------------------------------------------------------------


class TestGroupDLocalOnlyStillWorks:
    @pytest.mark.parametrize("role", OUTPUT_ROLES + GATEKEEPER_ROLES + LOCAL_ROLES)
    def test_d01_everything_falls_back_to_local(self, role: str) -> None:
        """一个云端都没配时必须照跑。"""
        mc.save_tier("C")
        assert _side(_router(with_cloud=False), role) == "local"

    def test_d02_narrowing_to_empty_does_not_silently_reopen(self) -> None:
        """``only_providers`` 收窄到空时交回 none，由调用方决定怎么回落。

        在那里自作主张放开，等于把"只在云端选"变成一句没有效力的话。
        """
        from core.multi_llm_router import TaskType

        r = _router(with_cloud=False)
        d = r.select_brain_for_task(TaskType.REASONING, only_providers=["anthropic"])
        assert d.provider == "none"

    @pytest.mark.parametrize("role", OUTPUT_ROLES + GATEKEEPER_ROLES + LOCAL_ROLES)
    def test_d03_the_hand_switch_keeps_all_of_it_here(self, role: str, monkeypatch) -> None:
        """「只用本地模型」开着:有云端也不用。"""
        monkeypatch.setenv("GALAXY_LOCAL_ONLY", "true")
        mc.save_tier("C")
        assert _side(_router(with_cloud=True), role) == "local"
