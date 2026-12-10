import asyncio
import shutil
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from mcp import Client

from conftest import CATALOG, MANIFESTS, MCP_CONFIGS
from governed_mcp.inventory import load_inventory, scan
from governed_mcp.server import build_server

T0 = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def assets(inventory_path):
    return load_inventory(inventory_path)["assets"]


def test_scan_discovers_every_kind(assets):
    kinds = Counter(a.kind for a in assets.values())
    assert kinds == {"agent": 4, "model": 4, "mcp_server": 4, "mcp_tool": 11, "dataset": 5, "source": 4}
    assert all(a.status == "active" and a.first_seen and a.last_seen for a in assets.values())


def test_servers_only_found_in_client_configs_are_unregistered(assets):
    for name in ("filesystem", "web-fetcher"):
        server = assets[f"mcp_server:{name}"]
        assert server.attributes["registered"] is False
        assert server.owner is None
        assert server.risk_tier == "medium"
        assert "found in an MCP client config but has no manifest" in server.risk_reasons
    governed = assets["mcp_server:governed-data"]
    assert governed.attributes["registered"] is True
    assert len(governed.discovered_in) == 3  # its manifest and both client configs


def test_secrets_in_client_configs_are_not_stored(inventory_path, assets):
    text = inventory_path.read_text(encoding="utf-8")
    assert "analyst-demo-key" not in text
    assert "example-not-a-real-token" not in text
    assert assets["mcp_server:cms-publisher"].attributes["env_keys"] == ["CMS_TOKEN"]


def test_unknown_references_are_reported(inventory_path):
    warnings = load_inventory(inventory_path)["warnings"]
    assert warnings == ["model:earnings-summarizer TRAINED_ON unknown asset dataset:analyst_call_transcripts"]


def test_rescan_detects_new_changed_and_removed(tmp_path):
    manifests = tmp_path / "manifests"
    shutil.copytree(MANIFESTS, manifests)
    out = tmp_path / "inventory.json"
    first = scan(manifests, MCP_CONFIGS, CATALOG, out, now=T0)
    assert len(first["changes"]["new"]) == len(first["assets"])

    model_file = manifests / "credit-signal-xgb.model.yaml"
    doc = yaml.safe_load(model_file.read_text())
    doc["trained_on"].append("market_prices")
    model_file.write_text(yaml.safe_dump(doc))
    (manifests / "credit-monitor.agent.yaml").unlink()
    (manifests / "pricing-bot.agent.yaml").write_text(
        "kind: agent\nname: pricing-bot\nowner: quant-platform@example.com\nmodels: [credit-signal-xgb]\n"
    )
    t1 = T0 + timedelta(days=1)
    second = scan(manifests, MCP_CONFIGS, CATALOG, out, now=t1)

    assert second["changes"] == {
        "new": ["agent:pricing-bot"],
        "changed": ["model:credit-signal-xgb"],
        "removed": ["agent:credit-monitor"],
    }
    removed = second["assets"]["agent:credit-monitor"]
    assert removed.status == "removed" and removed.last_seen == T0.isoformat()
    unchanged = second["assets"]["dataset:companies"]
    assert unchanged.first_seen == T0.isoformat() and unchanged.last_seen == t1.isoformat()

    third = scan(manifests, MCP_CONFIGS, CATALOG, out, now=t1 + timedelta(days=1))
    assert third["changes"] == {"new": [], "changed": [], "removed": []}  # tombstones are not re-reported


def test_invalid_manifest_fails_the_scan(tmp_path):
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    (manifests / "bad.model.yaml").write_text("kind: model\nname: x\nowner: o\nprovider: p\nhosting: cloud\n")
    with pytest.raises(ValueError, match="invalid manifest"):
        scan(manifests, [], CATALOG, tmp_path / "inventory.json")


def test_manifest_for_this_server_matches_its_real_tools(service, principal, assets):
    async def tool_names():
        async with Client(build_server(service, principal("analyst"))) as client:
            return {t.name for t in (await client.list_tools()).tools}

    declared = {a.name.split("/")[1] for a in assets.values() if a.id.startswith("mcp_tool:governed-data/")}
    assert declared == asyncio.run(tool_names())
