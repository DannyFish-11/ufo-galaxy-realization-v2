from __future__ import annotations

from core.network_graph_runtime import NetworkNode, reset_network_graph_runtime
from core.network_topology_runtime import TopologyNode, TopologyNodeKind, reset_network_topology_runtime
from core.nodes.node_fabric_registry import (
    NodeArchitecturalClass,
    NodeCapability,
    NodeInfo,
    NodeRole,
    NodeStatus,
    reset_node_fabric_registry,
)
from core.runtime_restart_recovery import RuntimeRestartRecoveryCoordinator
from core.runtime_truth_governance import TRUTH_GRADE_RECOVERABLE


def test_node_fabric_registry_restore_requires_revalidation(tmp_path, monkeypatch):
    import core.nodes.node_fabric_registry as node_mod

    state_path = str(tmp_path / "node_fabric_registry_state.json")
    monkeypatch.setattr(node_mod, "_DEFAULT_NODE_FABRIC_STATE_PATH", state_path)
    reset_node_fabric_registry(clear_durable_state=True)

    registry = node_mod.get_node_fabric_registry()
    registry.register(
        NodeInfo(
            node_id="node-alpha",
            role=NodeRole.AGENT,
            architectural_class=NodeArchitecturalClass.CAPABILITY_NODE,
            status=NodeStatus.HEALTHY,
            host="127.0.0.1",
            port=7777,
            capabilities=[NodeCapability(name="infer")],
        )
    )

    reset_node_fabric_registry()
    restored_registry = node_mod.get_node_fabric_registry()
    assert restored_registry.restore_durable_state() == 1

    restored = restored_registry.get("node-alpha")
    assert restored is not None
    assert restored.status == NodeStatus.OFFLINE
    assert restored.to_dict()["truth_governance"]["truth_grade"] == TRUTH_GRADE_RECOVERABLE
    assert restored_registry.get_metrics()["truth_governance"]["revalidation_pending_count"] == 1


def test_runtime_recovery_coordinator_restores_governed_runtime_surfaces(tmp_path, monkeypatch):
    import core.network_graph_runtime as graph_mod
    import core.network_topology_runtime as topo_mod
    import core.nodes.node_fabric_registry as node_mod

    monkeypatch.setattr(node_mod, "_DEFAULT_NODE_FABRIC_STATE_PATH", str(tmp_path / "nodes.json"))
    monkeypatch.setattr(graph_mod, "_DEFAULT_NETWORK_GRAPH_STATE_PATH", str(tmp_path / "graph.json"))
    monkeypatch.setattr(topo_mod, "_DEFAULT_NETWORK_TOPOLOGY_STATE_PATH", str(tmp_path / "topology.json"))
    reset_node_fabric_registry(clear_durable_state=True)
    reset_network_graph_runtime(clear_durable_state=True)
    reset_network_topology_runtime(clear_durable_state=True)

    node_mod.get_node_fabric_registry().register(
        NodeInfo(node_id="node-r1", role=NodeRole.WORKER, status=NodeStatus.HEALTHY)
    )
    graph_mod.get_network_graph_runtime().register_node(NetworkNode(node_id="node-r1"))
    topo_mod.get_network_topology_runtime().register_node(
        TopologyNode(node_id="node-r1", kind=TopologyNodeKind.RUNTIME_PROVIDER_NODE)
    )

    reset_node_fabric_registry()
    reset_network_graph_runtime()
    reset_network_topology_runtime()

    coord = RuntimeRestartRecoveryCoordinator()
    for name in (
        "_recover_mesh_sessions",
        "_recover_body_mesh",
        "_clear_webrtc_bindings",
        "_recover_hybrid_orchestration",
        "_recover_inflight_tasks",
        "_recover_session_truth",
        "_reconcile_continuation_waiters",
        "_verify_durable_truth_convergence",
        "_consolidate_multi_participant_recovery",
        "_verify_result_continuity_guard",
        "_evaluate_task_continuity",
    ):
        monkeypatch.setattr(coord, name, lambda report, _name=name: None)

    report = coord.run_recovery()

    assert report.node_registry_entries_restored == 1
    assert report.network_graph_nodes_restored == 1
    assert report.topology_nodes_restored == 1
    assert "node_registry" in report.degraded_recovery_surfaces
    assert "network_topology_runtime" in report.degraded_recovery_surfaces
