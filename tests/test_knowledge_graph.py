"""Graph queries. ``check_backend`` is shared with the optional Neo4j test so both
backends are held to the same expectations."""

import pytest

from governed_mcp.graph import NetworkXGraph, graph_elements, impact_analysis, model_lineage
from governed_mcp.inventory import load_inventory


def ids(entries):
    return {e["id"] for e in entries}


def check_backend(kg):
    impact = impact_analysis(kg, "dataset:esg_scores")
    assert ids(impact["affected"]["agent"]) == {"agent:esg-screening-agent", "agent:research-assistant"}
    assert ids(impact["affected"]["model"]) == {"model:esg-risk-classifier"}
    assert "mcp_server:governed-data" in ids(impact["affected"]["mcp_server"])
    assert "esg-research@example.com" in impact["notify_owners"]
    assert {"from": "model:esg-risk-classifier", "rel": "TRAINED_ON", "to": "dataset:esg_scores"} in impact["edges"]

    # a problem in companies reaches every derived dataset and, through them, every agent
    impact = impact_analysis(kg, "dataset:companies")
    assert ids(impact["affected"]["dataset"]) == {
        "dataset:fundamentals",
        "dataset:market_prices",
        "dataset:esg_scores",
        "dataset:valuation_snapshot",
    }
    assert len(impact["affected"]["agent"]) == 4

    lineage = model_lineage(kg, "model:esg-risk-classifier")
    assert ids(lineage["upstream_models"]) == {"model:news-embedder"}
    assert ids(lineage["training_datasets"]) == {"dataset:esg_scores", "dataset:companies"}
    assert set(lineage["sources"]) == {"source:vendor.esg_research", "source:vendor.reference_data"}
    flagged = {f["id"]: f["reasons"] for f in lineage["flagged_training_data"]}
    assert "pii: ir_contact_email, ir_contact_phone" in flagged["dataset:companies"]


@pytest.fixture(scope="module")
def kg(inventory_path):
    graph = NetworkXGraph()
    graph.load(*graph_elements(load_inventory(inventory_path)["assets"].values()))
    return graph


def test_networkx_backend(kg):
    check_backend(kg)


def test_lineage_separates_direct_and_derived_training_data(kg):
    lineage = model_lineage(kg, "model:earnings-summarizer")
    direct = {d["id"]: d["direct"] for d in lineage["training_datasets"]}
    assert direct == {
        "dataset:fundamentals": True,
        "dataset:analyst_call_transcripts": True,
        "dataset:companies": False,  # fundamentals is derived from companies
    }
    flagged = {f["id"]: f["reasons"] for f in lineage["flagged_training_data"]}
    assert flagged["dataset:analyst_call_transcripts"] == ["not in the data catalog (unknown provenance)"]


def test_unknown_references_become_placeholder_nodes(kg):
    assert kg.node("dataset:analyst_call_transcripts")["registered"] is False
    assert kg.node("owner:esg-research@example.com")["kind"] == "owner"


def test_removed_assets_leave_the_graph(inventory_path):
    assets = load_inventory(inventory_path)["assets"]
    assets["agent:esg-screening-agent"].status = "removed"
    graph = NetworkXGraph()
    graph.load(*graph_elements(assets.values()))
    assert graph.node("agent:esg-screening-agent") is None
    assert "agent" in impact_analysis(graph, "dataset:esg_scores")["affected"]  # research-assistant remains
