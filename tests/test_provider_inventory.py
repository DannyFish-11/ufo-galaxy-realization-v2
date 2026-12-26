"""厂商清单(``core/model_topology/provider_inventory.py``)与它的取值类型。"""

from __future__ import annotations

import pytest

from core.model_topology import (
    ModalityCapability,
    ProviderCategory,
    ProviderInventory,
    ScoringProfile,
    TopologyRole,
)
from core.model_topology.topology_types import ModelIdentity, ProviderIdentity
from tests.provider_inventory import inventory_of

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

OPENAI_DICT = {
    "provider": "openai",
    "model": "gpt-5.5",
    "models": ["gpt-5.5", "gpt-5.5-thinking", "gpt-4.1", "gpt-4o"],
    "speed_score": 8,
    "quality_score": 9,
    "available": True,
    "multimodal": True,
    "env_keys": ["OPENAI_API_KEY"],
}

ANTHROPIC_DICT = {
    "provider": "anthropic",
    "model": "claude-sonnet-4-6-20251022",
    "models": ["claude-opus-4-8-20250529", "claude-sonnet-4-6-20251022", "claude-haiku-4-5-20251001"],
    "speed_score": 7,
    "quality_score": 10,
    "available": True,
    "multimodal": True,
    "env_keys": ["ANTHROPIC_API_KEY"],
}

GROQ_DICT = {
    "provider": "groq",
    "model": "llama-3.3-70b-versatile",
    "models": ["llama-3.3-70b-versatile"],
    "speed_score": 10,
    "quality_score": 7,
    "available": False,
    "multimodal": False,
    "missing_env_key": "GROQ_API_KEY",
    "env_keys": ["GROQ_API_KEY"],
}

DEEPSEEK_DICT = {
    "provider": "deepseek",
    "model": "deepseek-v4-pro",
    "models": ["deepseek-v4-pro", "deepseek-ai/DeepSeek-V3", "deepseek-chat", "deepseek-reasoner"],
    "speed_score": 9,
    "quality_score": 8,
    "available": False,
    "multimodal": False,
    "missing_env_key": "DEEPSEEK_API_KEY",
    "env_keys": ["DEEPSEEK_API_KEY"],
}

ALL_PROVIDER_DICTS = [OPENAI_DICT, ANTHROPIC_DICT, GROQ_DICT, DEEPSEEK_DICT]


# ===========================================================================
# 6. build_inventory – batch normalisation
# ===========================================================================


class TestBuildInventory:
    def test_inventory_contains_all_providers(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        assert len(inventory) == len(ALL_PROVIDER_DICTS)

    def test_inventory_available_entries(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        available = inventory.available_entries()
        # openai and anthropic are available; groq and deepseek are not
        available_ids = {e.provider_id for e in available}
        assert "openai" in available_ids
        assert "anthropic" in available_ids
        assert "groq" not in available_ids
        assert "deepseek" not in available_ids

    def test_inventory_multimodal_entries(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        mm = inventory.multimodal_entries()
        mm_ids = {e.provider_id for e in mm}
        assert "openai" in mm_ids
        assert "anthropic" in mm_ids
        assert "groq" not in mm_ids

    def test_inventory_by_category_direct(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        directs = inventory.by_category(ProviderCategory.DIRECT)
        assert len(directs) == len(ALL_PROVIDER_DICTS)

    def test_inventory_top_by_quality(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        top = inventory.top_by_quality(n=1, available_only=False)
        assert top[0].entry.scoring.quality_score == 10  # anthropic

    def test_inventory_top_by_speed(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        top = inventory.top_by_speed(n=1, available_only=False)
        assert top[0].entry.scoring.speed_score == 10  # groq

    def test_inventory_get_by_provider_id(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        entry = inventory.get("openai")
        assert entry is not None
        assert entry.provider_id == "openai"

    def test_inventory_contains_operator(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        assert "openai" in inventory
        assert "nonexistent_provider" not in inventory

    def test_inventory_to_dict_is_serialisable(self):
        import json

        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        d = inventory.to_dict()
        # Should be JSON-serialisable (no non-serialisable types)
        serialised = json.dumps(d)
        recovered = json.loads(serialised)
        assert recovered["stats"]["total"] == len(ALL_PROVIDER_DICTS)

    def test_inventory_stats_counts(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        stats = inventory.to_dict()["stats"]
        assert stats["total"] == 4
        assert stats["available"] == 2
        assert stats["multimodal"] == 2


# ===========================================================================
# 8. ScoringProfile and ModalityCapability unit tests
# ===========================================================================


class TestValueObjects:
    def test_scoring_profile_composite(self):
        sp = ScoringProfile(speed_score=8, quality_score=9)
        assert sp.composite_score == 8.5

    def test_scoring_profile_invalid_range(self):
        with pytest.raises(ValueError):
            ScoringProfile(speed_score=0, quality_score=5)
        with pytest.raises(ValueError):
            ScoringProfile(speed_score=5, quality_score=11)

    def test_modality_from_flag_true(self):
        m = ModalityCapability.from_multimodal_flag(True)
        assert m.native_multimodal is True
        assert m.supports_vision is True

    def test_modality_from_flag_false(self):
        m = ModalityCapability.from_multimodal_flag(False)
        assert m.native_multimodal is False
        assert m.supports_vision is False

    def test_provider_identity_empty_id_raises(self):
        with pytest.raises(ValueError):
            ProviderIdentity(provider_id="")

    def test_model_identity_empty_model_id_raises(self):
        with pytest.raises(ValueError):
            ModelIdentity(model_id="", provider_id="openai")


# ===========================================================================
# 9. ProviderInventory edge cases
# ===========================================================================


class TestProviderInventoryEdgeCases:
    def test_empty_inventory(self):
        inv = ProviderInventory()
        assert len(inv) == 0
        assert inv.available_entries() == []
        assert inv.multimodal_entries() == []

    def test_get_nonexistent_returns_none(self):
        inv = ProviderInventory()
        assert inv.get("nonexistent") is None

    def test_duplicate_provider_overwrites(self):
        inventory = inventory_of(OPENAI_DICT, {**OPENAI_DICT, "quality_score": 6})
        assert len(inventory) == 1
        assert inventory.get("openai").entry.scoring.quality_score == 6

    def test_inventory_entry_to_dict_has_all_keys(self):
        d = inventory_of(OPENAI_DICT).get("openai").to_dict()
        for key in [
            "provider_id",
            "model_id",
            "category",
            "available",
            "native_multimodal",
            "speed_score",
            "quality_score",
            "composite_score",
        ]:
            assert key in d, f"Missing key: {key}"

    def test_by_role_returns_matching_entries(self):
        inventory = inventory_of(*ALL_PROVIDER_DICTS)
        mm_entries = inventory.by_role(TopologyRole.MULTIMODAL_CORE)
        mm_ids = {e.provider_id for e in mm_entries}
        assert "openai" in mm_ids
        assert "anthropic" in mm_ids
        assert "groq" not in mm_ids
