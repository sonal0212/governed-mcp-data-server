"""Risk classification for inventoried assets.

An asset's risk comes from what it can reach: the asset itself plus everything
it depends on through USES / EXPOSES / READS / TRAINED_ON / model DERIVED_FROM.
Traversal stops at datasets (a dataset's upstreams are lineage, not access).
Data reached through a tool on a ``policy_enforced`` server is masked by policy.

| Rule                      | Tier   |
|---------------------------|--------|
| reaches PII, unmasked              | high   |
| reaches a write-capable tool       | high   |
| reaches PII, masked by policy      | medium |
| reaches confidential data          | medium |
| reaches an external model provider | medium |
| depends on an unregistered asset   | medium |
| unregistered MCP server / no owner | medium |
"""

from __future__ import annotations

from collections import deque

from governed_mcp.graph import DEPENDENCY_RELS, NetworkXGraph, graph_elements
from governed_mcp.inventory import Asset

TIERS = ("low", "medium", "high")
_OWNED_KINDS = {"agent", "model", "mcp_server", "mcp_tool", "dataset"}


def _reach(kg: NetworkXGraph, start: str) -> dict[str, bool]:
    """Nodes reachable from ``start`` -> whether *every* path to them is policy-masked."""
    masked_only: dict[str, bool] = {start: False}
    queue = deque([(start, False)])
    while queue:
        node_id, masked = queue.popleft()
        node = kg.g.nodes[node_id]
        if node.get("kind") == "dataset":
            continue
        masked = masked or bool(node.get("kind") == "mcp_tool" and node.get("policy_enforced"))
        for _, nxt, data in kg.g.out_edges(node_id, data=True):
            if data["rel"] not in DEPENDENCY_RELS:
                continue
            seen = masked_only.get(nxt)
            if seen is None or (seen and not masked):  # revisit if we found an unmasked path
                masked_only[nxt] = masked
                queue.append((nxt, masked))
    return masked_only


def assess(kg: NetworkXGraph, asset: Asset) -> tuple[str, list[str]]:
    findings: list[tuple[str, str]] = []
    reached = _reach(kg, asset.id)

    def names(pred, masked: bool | None = None) -> list[str]:
        return sorted(n for n, m in reached.items() if (masked is None or m == masked) and pred(kg.g.nodes[n]))

    is_dataset = lambda n: n.get("kind") == "dataset"  # noqa: E731
    pii_open = names(lambda n: is_dataset(n) and n.get("pii_columns"), masked=False)
    pii_masked = names(lambda n: is_dataset(n) and n.get("pii_columns"), masked=True)
    confidential = names(lambda n: is_dataset(n) and n.get("confidential_columns"), masked=False)
    writers = names(lambda n: n.get("kind") == "mcp_tool" and n.get("read_only") is False)
    external = names(lambda n: n.get("kind") == "model" and n.get("hosting") == "external")
    unregistered = [n for n in names(lambda n: not n.get("registered", True)) if n != asset.id]

    if pii_open:
        findings.append(("high", f"PII, unmasked: {', '.join(pii_open)}"))
    if writers:
        findings.append(("high", f"write-capable tool: {', '.join(writers)}"))
    if pii_masked:
        findings.append(("medium", f"PII, masked by policy: {', '.join(pii_masked)}"))
    if confidential:
        findings.append(("medium", f"confidential data: {', '.join(confidential)}"))
    if external:
        findings.append(("medium", f"external model provider: {', '.join(external)}"))
    if unregistered:
        findings.append(("medium", f"depends on unregistered asset: {', '.join(unregistered)}"))
    if asset.attributes.get("registered") is False:
        findings.append(("medium", "found in an MCP client config but has no manifest"))
    if asset.kind in _OWNED_KINDS and not asset.owner:
        findings.append(("medium", "no registered owner"))

    tier = max((t for t, _ in findings), key=TIERS.index, default="low")
    return tier, [reason for _, reason in findings]


def classify(assets: dict[str, Asset]) -> None:
    """Set ``risk_tier`` and ``risk_reasons`` on every active asset, in place."""
    kg = NetworkXGraph()
    kg.load(*graph_elements(assets.values()))
    for asset in assets.values():
        if asset.status == "active":
            asset.risk_tier, asset.risk_reasons = assess(kg, asset)
