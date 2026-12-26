"""测试共用:把一批厂商描述拼成 ProviderInventory(供型号选择那几组测试当输入)。"""

from core.model_topology import (
    AggregatorKind,
    AggregatorRouterHint,
    AvailabilityStatus,
    ModalityCapability,
    ModelIdentity,
    NormalizedTopologyEntry,
    ProviderCategory,
    ProviderIdentity,
    ProviderInventory,
    ProviderInventoryEntry,
    ScoringProfile,
    TopologyRole,
)

_ROLE_KIND = {
    TopologyRole.MULTIMODAL_CORE: AggregatorKind.MULTIMODAL_CORE_AGGREGATOR,
    TopologyRole.REASONING: AggregatorKind.REASONING_AGGREGATOR,
    TopologyRole.EXECUTION: AggregatorKind.EXECUTION_AGGREGATOR,
}


def _entry(d) -> NormalizedTopologyEntry:
    pid, multimodal = d["provider"], d["multimodal"]
    roles = [TopologyRole.MULTIMODAL_CORE, TopologyRole.GENERAL] if multimodal else []
    if d["quality_score"] >= 10:
        roles.append(TopologyRole.REASONING)
    if d["speed_score"] >= 9:
        roles.append(TopologyRole.EXECUTION)
    return NormalizedTopologyEntry(
        provider=ProviderIdentity(provider_id=pid, display_name=pid.capitalize()),
        model=ModelIdentity(d["model"], pid, alternatives=[m for m in d["models"] if m != d["model"]]),
        modality=ModalityCapability.from_multimodal_flag(multimodal),
        scoring=ScoringProfile(speed_score=d["speed_score"], quality_score=d["quality_score"]),
        availability=AvailabilityStatus(d["available"], d.get("missing_env_key"), d["env_keys"]),
        category=ProviderCategory.DIRECT,
        role_hints=roles or [TopologyRole.GENERAL],
    )


def inventory_of(*providers) -> ProviderInventory:
    entries = [_entry(d) for d in providers]
    return ProviderInventory(
        entries=[ProviderInventoryEntry(entry=e) for e in entries],
        aggregator_hints=[
            AggregatorRouterHint(
                kind=kind,
                label=kind.value,
                candidate_provider_ids=[e.provider.provider_id for e in entries if role in e.role_hints],
            )
            for role, kind in _ROLE_KIND.items()
        ],
    )
