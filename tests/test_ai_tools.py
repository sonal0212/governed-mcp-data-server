"""The inventory and graph tools under the existing RBAC and audit model."""

import asyncio

import pytest
from mcp import Client

from governed_mcp.policy import AccessDenied
from governed_mcp.server import build_server
from governed_mcp.service import GovernedDataService, InventoryError


def call(service, principal, tool, args):
    async def scenario():
        async with Client(build_server(service, principal)) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(scenario())


def test_list_ai_assets_over_mcp(service, principal):
    result = call(service, principal("analyst"), "list_ai_assets", {"kind": "agent", "risk_tier": "high"})
    assert not result.is_error
    payload = result.structured_content
    assert [a["id"] for a in payload["assets"]] == ["agent:esg-screening-agent", "agent:report-publisher"]
    assert payload["assets"][0]["owner"] == "esg-research@example.com"
    assert service.audit.read()[-1]["tool"] == "list_ai_assets"


def test_dataset_entries_say_whether_the_caller_can_read_them(service, principal):
    assets = service.list_ai_assets(principal("analyst"), kind="dataset")["assets"]
    access = {a["id"]: a["accessible"] for a in assets}
    assert access["dataset:esg_scores"] is False
    assert access["dataset:companies"] is True


def test_roles_without_inventory_permission_are_denied_and_audited(service, principal):
    result = call(service, principal("emea_analyst"), "list_ai_assets", {})
    assert result.is_error
    assert "may not read the AI asset inventory" in result.content[0].text
    assert service.audit.read()[-1]["decision"] == "deny"


def test_impact_analysis_requires_access_to_the_dataset(service, principal):
    with pytest.raises(AccessDenied):
        service.impact_analysis(principal("analyst"), "esg_scores")


def test_impact_analysis_includes_current_quality(service, principal):
    result = service.impact_analysis(principal("data_steward"), "dataset:esg_scores")
    assert result["quality"] == {"status": "fail", "failed": ["freshness"]}  # the seed leaves ESG stale
    assert "agent:esg-screening-agent" in {a["id"] for a in result["affected"]["agent"]}
    assert service.audit.read()[-1]["datasets"] == ["esg_scores"]


def test_model_lineage_marks_access_and_audits_training_data(service, principal):
    result = service.model_lineage(principal("analyst"), "esg-risk-classifier")
    access = {d["id"]: d["accessible"] for d in result["training_datasets"]}
    assert access == {"dataset:companies": True, "dataset:esg_scores": False}
    assert service.audit.read()[-1]["datasets"] == ["companies", "esg_scores"]


def test_get_asset_unknown_and_forbidden(service, principal):
    result = call(service, principal("analyst"), "get_asset", {"asset_id": "model:nope"})
    assert result.is_error and "Inventory: unknown asset" in result.content[0].text
    with pytest.raises(AccessDenied):
        service.get_asset(principal("analyst"), "dataset:esg_scores")
    record = service.get_asset(principal("analyst"), "model:esg-risk-classifier")
    assert record["attributes"]["artifact_uri"].startswith("s3://")


def test_missing_inventory_gives_an_actionable_error(warehouse, tmp_path, principal):
    from conftest import CATALOG, POLICIES

    service = GovernedDataService.from_paths(
        CATALOG, POLICIES, warehouse, tmp_path / "audit.jsonl", tmp_path / "missing.json"
    )
    with pytest.raises(InventoryError, match="governed-mcp-scan"):
        service.list_ai_assets(principal("analyst"))
