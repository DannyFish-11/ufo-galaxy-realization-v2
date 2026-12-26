"""
core/model_topology/__init__.py
================================
Public surface of the V2 Model Topology Bridge package.

Provider inventory, supply graph and router over the normalized topology types.

Quick start::

    from core.model_topology import TopologyRouter, build_inventory_from_config_authority

    router = TopologyRouter(build_inventory_from_config_authority())

See ``docs/MODEL_SUPPLY_TOPOLOGY.md`` for the topology core design.
"""

# --- Canonical model supply state (PR-18) ---
from .canonical_model_supply_state import (
    CanonicalModelSupplyState,
    NativeMultimodalCapability,
    NativeMultimodalCapabilityRegistry,
    ProviderHealthStatus,
    ProviderLocalityClass,
    ProviderSupplyRecord,
    build_canonical_model_supply_state,
    build_canonical_model_supply_state_from_router,
)

# --- Config-authority-driven inventory (PR-4) ---
from .inventory_from_config import (
    INVENTORY_CONFIG_AUTHORITY,
    build_candidate_pool,
    build_inventory_from_config_authority,
    get_oneapi_candidate_state,
    merge_config_authority_into_inventory,
)

# --- Topology core (PR-2) ---
from .model_node import EdgeKind, LocalityHint, ModelNode, node_from_entry

# --- Model selection policy engine (PR-25) ---
from .model_selection_policy import (
    ModelSelectionDecision,
    ModelSelectionPolicy,
    ModelSelectionPolicyEngine,
    SelectionDimension,
    SelectionReason,
    SelectionReasonCode,
    build_model_selection_policy_from_perception,
)
from .model_supply_graph import GraphEdge, ModelSupplyGraph
from .model_weight_field import ModelWeightField, apply_weight_fields, compute_weight_field
from .provider_inventory import ProviderInventory, ProviderInventoryEntry
from .routing_policy import PolicyConfig
from .topology_router import TopologyRoutePlan, TopologyRouter
from .topology_types import (
    AggregatorKind,
    AggregatorRouterHint,
    AvailabilityStatus,
    ModalityCapability,
    ModelIdentity,
    NormalizedTopologyEntry,
    ProviderCategory,
    ProviderIdentity,
    ScoringProfile,
    TopologyRole,
)

__all__ = [
    # Inventory
    "ProviderInventory",
    "ProviderInventoryEntry",
    # Normalized topology types
    "AggregatorKind",
    "AggregatorRouterHint",
    "AvailabilityStatus",
    "ModalityCapability",
    "ModelIdentity",
    "NormalizedTopologyEntry",
    "ProviderCategory",
    "ProviderIdentity",
    "ScoringProfile",
    "TopologyRole",
    # Topology core (PR-2)
    "EdgeKind",
    "GraphEdge",
    "LocalityHint",
    "ModelNode",
    "ModelSupplyGraph",
    "ModelWeightField",
    "PolicyConfig",
    "TopologyRoutePlan",
    "TopologyRouter",
    "apply_weight_fields",
    "compute_weight_field",
    "node_from_entry",
    # Canonical model supply state (PR-18)
    "CanonicalModelSupplyState",
    "NativeMultimodalCapability",
    "NativeMultimodalCapabilityRegistry",
    "ProviderHealthStatus",
    "ProviderLocalityClass",
    "ProviderSupplyRecord",
    "build_canonical_model_supply_state",
    "build_canonical_model_supply_state_from_router",
    # Model selection policy engine (PR-25)
    "ModelSelectionDecision",
    "ModelSelectionPolicy",
    "ModelSelectionPolicyEngine",
    "SelectionDimension",
    "SelectionReason",
    "SelectionReasonCode",
    "build_model_selection_policy_from_perception",
    # Config-authority-driven inventory (PR-4)
    "INVENTORY_CONFIG_AUTHORITY",
    "build_inventory_from_config_authority",
    "build_candidate_pool",
    "get_oneapi_candidate_state",
    "merge_config_authority_into_inventory",
]
