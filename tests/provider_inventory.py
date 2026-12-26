"""测试共用:把一批厂商快照拼成 ProviderInventory(供型号选择那几组测试当输入)。"""

from core.model_topology.provider_inventory import ProviderInventory, ProviderInventoryEntry


def inventory_of(bridge, snapshots, node_entries=(), router_semantics=None):
    entries = [bridge.bridge_provider(s) for s in snapshots] + [bridge.bridge_node_api(n) for n in node_entries]
    return ProviderInventory(
        entries=[ProviderInventoryEntry(entry=e) for e in entries],
        aggregator_hints=bridge.extract_aggregator_hints(entries, router_semantics=router_semantics),
    )
