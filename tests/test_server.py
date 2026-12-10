"""End-to-end: drive the real MCP server in-process through the MCP client."""

import asyncio
import json

from mcp import Client

from governed_mcp.server import build_server


def run(coro):
    return asyncio.run(coro)


def test_tools_and_resources_are_registered(service, principal):
    server = build_server(service, principal("analyst"))

    async def scenario():
        async with Client(server) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            resources = {str(r.uri) for r in (await client.list_resources()).resources}
            return tools, resources

    tools, resources = run(scenario())
    assert tools == {
        "list_datasets",
        "describe_dataset",
        "query_dataset",
        "get_lineage",
        "check_quality",
        "list_ai_assets",
        "get_asset",
        "impact_analysis",
        "model_lineage",
    }
    assert resources == {"catalog://datasets", "metrics://prometheus"}


def test_query_over_mcp_returns_structured_governed_result(service, principal):
    server = build_server(service, principal("analyst"))

    async def scenario():
        async with Client(server) as client:
            return await client.call_tool(
                "query_dataset", {"sql": "SELECT ticker, ir_contact_email FROM companies LIMIT 2"}
            )

    result = run(scenario())
    assert not result.is_error
    payload = result.structured_content
    assert payload["row_count"] == 2
    assert all("***@" in row[1] for row in payload["rows"])


def test_denial_over_mcp_is_a_tool_error_and_is_audited(service, principal):
    server = build_server(service, principal("analyst"))

    async def scenario():
        async with Client(server) as client:
            return await client.call_tool("query_dataset", {"sql": "DROP TABLE companies"})

    result = run(scenario())
    assert result.is_error
    assert "Denied: only read-only SELECT" in result.content[0].text
    assert service.audit.read()[-1]["decision"] == "deny"


def test_catalog_resource_is_filtered_by_role(service, principal):
    server = build_server(service, principal("emea_analyst"))

    async def scenario():
        async with Client(server) as client:
            return await client.read_resource("catalog://datasets")

    result = run(scenario())
    doc = json.loads(result.contents[0].text)
    assert "esg_scores" not in doc["datasets"]
    assert "ir_contact_email" not in doc["datasets"]["companies"]["columns"]
