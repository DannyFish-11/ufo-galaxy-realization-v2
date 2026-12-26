"""任务记录(core/task_graph_runtime.py)里「谁登记的」与「派给哪台设备」。"""

from __future__ import annotations

from types import SimpleNamespace

from core.task_graph_runtime import (
    WorkflowContributorKind,
    envelope_to_graph_node,
)

# ===========================================================================
# O) GALAXY_ORCHESTRATOR_GRAPH_CONTRIBUTOR sentinel
# ===========================================================================


def test_O01_galaxy_orchestrator_graph_contributor_importable() -> None:
    """Verify the sentinel is present in the galaxy_orchestrator source file."""
    import os

    path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "galaxy_gateway",
        "orchestrator",
        "galaxy_orchestrator.py",
    )
    with open(path) as f:
        source = f.read()
    assert "GALAXY_ORCHESTRATOR_GRAPH_CONTRIBUTOR" in source


def test_O02_galaxy_orchestrator_graph_contributor_value() -> None:
    """Verify the sentinel value contains the expected substring."""
    import os

    path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "galaxy_gateway",
        "orchestrator",
        "galaxy_orchestrator.py",
    )
    with open(path) as f:
        source = f.read()
    assert '"GALAXY_ORCHESTRATOR' in source or "'GALAXY_ORCHESTRATOR" in source


# ===========================================================================
# S) WorkflowContributorKind covers expected names
# ===========================================================================


def test_S01_contributor_kinds_include_expected() -> None:
    expected = {
        "galaxy_orchestrator",
        "unified_orchestrator",
        "e2e_orchestrator",
        "openclawd",
        "scheduler",
        "command_router",
        "unknown",
    }
    actual = {c.value for c in WorkflowContributorKind}
    assert expected.issubset(actual)


# ===========================================================================
# T) envelope_to_graph_node maps targets to device_id
# ===========================================================================


def test_T01_targets_mapped_to_device_id() -> None:
    env = SimpleNamespace(
        task_id="tg1",
        trace_id="tr",
        session_id="s",
        tool_name="t",
        targets=["device_phone"],
    )
    node = envelope_to_graph_node(env)
    assert node.device_id == "device_phone"


def test_T02_empty_targets_gives_empty_device_id() -> None:
    env = SimpleNamespace(
        task_id="tg2",
        trace_id="tr",
        session_id="s",
        tool_name="t",
        targets=[],
    )
    node = envelope_to_graph_node(env)
    assert node.device_id == ""


# ===========================================================================
# U) device_id override
# ===========================================================================


def test_U01_device_id_override_wins() -> None:
    env = SimpleNamespace(
        task_id="ov1",
        trace_id="tr",
        session_id="s",
        tool_name="t",
        targets=["device_phone"],
    )
    node = envelope_to_graph_node(env, device_id="override_device")
    assert node.device_id == "override_device"
