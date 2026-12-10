import pytest

from governed_mcp.inventory import load_inventory


@pytest.fixture(scope="module")
def assets(inventory_path):
    return load_inventory(inventory_path)["assets"]


@pytest.mark.parametrize(
    ("asset_id", "tier", "reason"),
    [
        # trained on datasets with PII columns, outside any masking policy
        ("model:esg-risk-classifier", "high", "PII, unmasked: dataset:companies, dataset:esg_scores"),
        ("agent:esg-screening-agent", "high", "PII, unmasked: dataset:companies, dataset:esg_scores"),
        # PII is only reachable through the policy-enforced governed-data tools
        ("agent:research-assistant", "medium", "PII, masked by policy: dataset:companies, dataset:esg_scores"),
        ("agent:report-publisher", "high", "write-capable tool: mcp_tool:cms-publisher/publish_report"),
        ("model:earnings-summarizer", "medium", "external model provider: model:earnings-summarizer"),
        ("model:earnings-summarizer", "medium", "depends on unregistered asset: dataset:analyst_call_transcripts"),
        ("agent:credit-monitor", "low", None),
        ("dataset:companies", "high", "PII, unmasked: dataset:companies"),
        # fundamentals derives from companies, but lineage is not access: no PII here
        ("dataset:fundamentals", "low", None),
        ("mcp_server:web-fetcher", "medium", "no registered owner"),
    ],
)
def test_risk_tiers(assets, asset_id, tier, reason):
    asset = assets[asset_id]
    assert asset.risk_tier == tier
    if reason:
        assert reason in asset.risk_reasons
    else:
        assert asset.risk_reasons == []


def test_unmasked_path_wins_over_masked_path(assets):
    # esg-screening-agent reaches companies both via governed-data (masked) and its model (unmasked)
    reasons = assets["agent:esg-screening-agent"].risk_reasons
    assert not any(r.startswith("PII, masked by policy") for r in reasons)
