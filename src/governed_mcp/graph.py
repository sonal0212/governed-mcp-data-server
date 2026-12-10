"""Knowledge graph of AI assets: models, agents, MCP servers/tools, datasets, sources, owners.

Edges point from the dependent to its dependency:

    agent -USES-> model | mcp_tool        mcp_server -EXPOSES-> mcp_tool
    mcp_tool -READS-> dataset             model -TRAINED_ON-> dataset
    model -DERIVED_FROM-> model           dataset -DERIVED_FROM-> dataset | source
    any -OWNED_BY-> owner

Two backends implement the same five-method interface: ``NetworkXGraph``
(in-process, the default and what tests use) and ``Neo4jGraph`` (optional
extra). ``impact_analysis`` and ``model_lineage`` are written once against
that interface.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from typing import Any, Protocol

import networkx as nx

from governed_mcp.inventory import Asset

Node = dict[str, Any]
Edge = tuple[str, str, str]  # (from, rel, to)

DEPENDENCY_RELS = ("USES", "EXPOSES", "READS", "TRAINED_ON", "DERIVED_FROM")  # everything but OWNED_BY
LINEAGE_RELS = ("TRAINED_ON", "DERIVED_FROM")


def graph_elements(assets: Iterable[Asset]) -> tuple[list[Node], list[Edge]]:
    """Nodes and edges for the active assets. Unknown relation targets become
    placeholder nodes with ``registered: false`` so gaps stay visible."""
    active = [a for a in assets if a.status == "active"]
    nodes: dict[str, Node] = {
        a.id: {
            "id": a.id,
            "kind": a.kind,
            "name": a.name,
            "owner": a.owner,
            "risk_tier": a.risk_tier,
            "registered": a.attributes.get("registered", True),
            **{k: v for k, v in a.attributes.items() if k != "registered"},
        }
        for a in active
    }
    edges: list[Edge] = []
    for a in active:
        for rel in a.relations:
            if rel.target not in nodes:
                kind, _, name = rel.target.partition(":")
                nodes[rel.target] = {"id": rel.target, "kind": kind, "name": name, "registered": kind == "owner"}
            edges.append((a.id, rel.type, rel.target))
    return list(nodes.values()), edges


class KnowledgeGraph(Protocol):
    def load(self, nodes: list[Node], edges: list[Edge]) -> None: ...
    def node(self, node_id: str) -> Node | None: ...
    def dependents(self, node_id: str, rels: tuple[str, ...]) -> set[str]: ...  # transitive, reverse edges
    def dependencies(self, node_id: str, rels: tuple[str, ...]) -> set[str]: ...  # transitive, forward edges
    def edges_among(self, ids: set[str]) -> list[Edge]: ...


class NetworkXGraph:
    def __init__(self) -> None:
        self.g = nx.DiGraph()

    def load(self, nodes: list[Node], edges: list[Edge]) -> None:
        self.g = nx.DiGraph()
        self.g.add_nodes_from((n["id"], n) for n in nodes)
        self.g.add_edges_from((a, b, {"rel": rel}) for a, rel, b in edges)

    def node(self, node_id: str) -> Node | None:
        return dict(self.g.nodes[node_id]) if node_id in self.g else None

    def _view(self, rels: tuple[str, ...]) -> nx.DiGraph:
        return nx.subgraph_view(self.g, filter_edge=lambda a, b: self.g[a][b]["rel"] in rels)

    def dependents(self, node_id: str, rels: tuple[str, ...]) -> set[str]:
        return nx.ancestors(self._view(rels), node_id) if node_id in self.g else set()

    def dependencies(self, node_id: str, rels: tuple[str, ...]) -> set[str]:
        return nx.descendants(self._view(rels), node_id) if node_id in self.g else set()

    def edges_among(self, ids: set[str]) -> list[Edge]:
        return sorted((a, d["rel"], b) for a, b, d in self.g.edges(data=True) if a in ids and b in ids)


# Labels and relationship types are interpolated into Cypher, so only these are allowed.
NEO4J_LABELS = {
    "agent": "Agent",
    "model": "Model",
    "mcp_server": "MCPServer",
    "mcp_tool": "MCPTool",
    "dataset": "Dataset",
    "source": "Source",
    "owner": "Owner",
}
NEO4J_RELS = {*DEPENDENCY_RELS, "OWNED_BY"}


class Neo4jGraph:
    """Same interface, backed by Neo4j. Install with ``pip install -e ".[neo4j]"``.

    Every node carries the ``AIAsset`` label (unique ``id``) plus a kind label
    such as ``:Model``. ``load`` upserts nodes with MERGE, deletes nodes that are
    no longer in the inventory, and re-syncs edges, in one transaction.
    """

    def __init__(self, uri: str, user: str, password: str) -> None:
        from neo4j import GraphDatabase  # optional dependency

        self.driver = GraphDatabase.driver(uri, auth=(user, password))
        self.driver.verify_connectivity()
        self.driver.execute_query("CREATE CONSTRAINT ai_asset_id IF NOT EXISTS FOR (n:AIAsset) REQUIRE n.id IS UNIQUE")

    @classmethod
    def from_env(cls) -> Neo4jGraph:
        return cls(
            os.environ.get("NEO4J_URI", "bolt://localhost:7687"),
            os.environ.get("NEO4J_USER", "neo4j"),
            os.environ.get("NEO4J_PASSWORD", "neo4j-demo-password"),
        )

    def close(self) -> None:
        self.driver.close()

    def load(self, nodes: list[Node], edges: list[Edge]) -> None:
        def write(tx) -> None:
            tx.run("MATCH (n:AIAsset) WHERE NOT n.id IN $ids DETACH DELETE n", ids=[n["id"] for n in nodes])
            tx.run("MATCH (:AIAsset)-[r]->(:AIAsset) DELETE r")
            for kind, label in NEO4J_LABELS.items():
                rows = [
                    {"id": n["id"], "name": n["name"], "props": json.dumps(n, default=str)}
                    for n in nodes
                    if n["kind"] == kind
                ]
                tx.run(
                    f"UNWIND $rows AS r MERGE (n:AIAsset {{id: r.id}}) "
                    f"SET n:{label}, n.kind = $kind, n.name = r.name, n.props = r.props",
                    rows=rows,
                    kind=kind,
                )
            for rel in sorted(NEO4J_RELS):
                pairs = [[a, b] for a, r, b in edges if r == rel]
                tx.run(
                    "UNWIND $pairs AS p MATCH (a:AIAsset {id: p[0]}), (b:AIAsset {id: p[1]}) "
                    f"MERGE (a)-[:{rel}]->(b)",
                    pairs=pairs,
                )

        with self.driver.session() as session:
            session.execute_write(write)

    def node(self, node_id: str) -> Node | None:
        records, _, _ = self.driver.execute_query("MATCH (n:AIAsset {id: $id}) RETURN n.props AS props", id=node_id)
        return json.loads(records[0]["props"]) if records else None

    def _ids(self, cypher: str, node_id: str) -> set[str]:
        records, _, _ = self.driver.execute_query(cypher, id=node_id)
        return {r["id"] for r in records}

    @staticmethod
    def _rels(rels: tuple[str, ...]) -> str:
        if not set(rels) <= NEO4J_RELS:
            raise ValueError(f"unknown relationship types: {rels}")
        return "|".join(rels)

    def dependents(self, node_id: str, rels: tuple[str, ...]) -> set[str]:
        return self._ids(
            f"MATCH (n:AIAsset)-[:{self._rels(rels)}*1..]->(:AIAsset {{id: $id}}) RETURN DISTINCT n.id AS id", node_id
        )

    def dependencies(self, node_id: str, rels: tuple[str, ...]) -> set[str]:
        return self._ids(
            f"MATCH (:AIAsset {{id: $id}})-[:{self._rels(rels)}*1..]->(n:AIAsset) RETURN DISTINCT n.id AS id", node_id
        )

    def edges_among(self, ids: set[str]) -> list[Edge]:
        records, _, _ = self.driver.execute_query(
            "MATCH (a:AIAsset)-[r]->(b:AIAsset) WHERE a.id IN $ids AND b.id IN $ids "
            "RETURN a.id AS a, type(r) AS rel, b.id AS b",
            ids=sorted(ids),
        )
        return sorted((r["a"], r["rel"], r["b"]) for r in records)


# -- queries (backend-independent) ---------------------------------------------


def _summary(kg: KnowledgeGraph, node_id: str) -> Node:
    n = kg.node(node_id) or {"id": node_id}
    return {k: n.get(k) for k in ("id", "owner", "risk_tier", "registered") if k in n}


def impact_analysis(kg: KnowledgeGraph, dataset_id: str) -> dict[str, Any]:
    """Everything that directly or transitively depends on ``dataset_id``:
    derived datasets, models trained on them, tools that read them, the servers
    exposing those tools and the agents using any of these."""
    affected = kg.dependents(dataset_id, DEPENDENCY_RELS)
    by_kind: dict[str, list[Node]] = {}
    for node_id in sorted(affected):
        by_kind.setdefault(node_id.partition(":")[0], []).append(_summary(kg, node_id))
    owners = sorted({n["owner"] for nodes in by_kind.values() for n in nodes if n.get("owner")})
    return {
        "dataset": dataset_id,
        "affected": by_kind,
        "affected_count": len(affected),
        "notify_owners": owners,
        "edges": [{"from": a, "rel": r, "to": b} for a, r, b in kg.edges_among(affected | {dataset_id})],
    }


def _training_data_flags(d: Node) -> list[str]:
    flags = [f"pii: {', '.join(d['pii_columns'])}"] if d["pii_columns"] else []
    flags += [f"confidential: {', '.join(d['confidential_columns'])}"] if d["confidential_columns"] else []
    return flags + ([] if d["registered"] else ["not in the data catalog (unknown provenance)"])


def model_lineage(kg: KnowledgeGraph, model_id: str) -> dict[str, Any]:
    """Upstream lineage of a model: base models, training datasets (direct and
    the datasets they derive from) and the external sources at the root."""
    upstream = kg.dependencies(model_id, LINEAGE_RELS)
    nodes = {node_id: kg.node(node_id) or {"id": node_id} for node_id in sorted(upstream)}
    direct = {b for a, rel, b in kg.edges_among(upstream | {model_id}) if a == model_id and rel == "TRAINED_ON"}

    def dataset_entry(n: Node) -> Node:
        return {
            "id": n["id"],
            "direct": n["id"] in direct,
            "registered": n.get("registered", True),
            "classification": n.get("classification"),
            "pii_columns": n.get("pii_columns", []),
            "confidential_columns": n.get("confidential_columns", []),
        }

    datasets = [dataset_entry(n) for n in nodes.values() if n.get("kind") == "dataset"]
    return {
        "model": model_id,
        "upstream_models": [_summary(kg, i) for i, n in nodes.items() if n.get("kind") == "model"],
        "training_datasets": datasets,
        "sources": [i for i, n in nodes.items() if n.get("kind") == "source"],
        "flagged_training_data": [
            {"id": d["id"], "reasons": reasons} for d in datasets if (reasons := _training_data_flags(d))
        ],
        "edges": [{"from": a, "rel": r, "to": b} for a, r, b in kg.edges_among(upstream | {model_id})],
    }
