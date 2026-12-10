import pytest

from governed_mcp.catalog import Catalog
from governed_mcp.policy import AccessDenied


def edges(graph):
    return {(e["from"], e["to"]) for e in graph["edges"]}


def test_upstream_lineage_is_transitive(catalog):
    graph = catalog.lineage("valuation_snapshot", "upstream")
    assert ("fundamentals", "valuation_snapshot") in edges(graph)
    assert ("market_prices", "valuation_snapshot") in edges(graph)
    assert ("exchange.eod_prices", "market_prices") in edges(graph)
    assert ("vendor.reference_data", "companies") in edges(graph)
    kinds = {n["id"]: n["kind"] for n in graph["nodes"]}
    assert kinds["exchange.eod_prices"] == "source"
    assert kinds["fundamentals"] == "dataset"


def test_downstream_lineage_shows_impact(catalog):
    graph = catalog.lineage("companies", "downstream")
    impacted = {n["id"] for n in graph["nodes"]}
    assert impacted == {"companies", "fundamentals", "market_prices", "esg_scores", "valuation_snapshot"}


def test_catalog_rejects_unknown_upstream():
    with pytest.raises(ValueError, match="unknown upstream"):
        Catalog.model_validate(
            {
                "version": "x",
                "datasets": {
                    "a": {
                        "description": "",
                        "owner": "o",
                        "classification": "public",
                        "upstreams": ["ghost"],
                        "columns": {"id": {"type": "VARCHAR", "classification": "public"}},
                    }
                },
            }
        )


def test_lineage_tool_marks_inaccessible_nodes(service, principal):
    graph = service.get_lineage(principal("analyst"), "companies", "downstream")
    access = {n["id"]: n.get("accessible") for n in graph["nodes"]}
    assert access["esg_scores"] is False
    assert access["fundamentals"] is True


def test_lineage_requires_access_to_root(service, principal):
    with pytest.raises(AccessDenied):
        service.get_lineage(principal("analyst"), "esg_scores")


def test_query_results_carry_lineage(service, principal):
    result = service.query_dataset(
        principal("analyst"),
        "SELECT c.ticker, v.pe_ratio FROM valuation_snapshot v JOIN companies c USING (company_id) LIMIT 3",
    )
    assert result["lineage"] == {
        "companies": ["vendor.reference_data"],
        "valuation_snapshot": ["fundamentals", "market_prices"],
    }
    assert result["catalog_version"] == service.catalog.version
