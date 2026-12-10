"""MCP server: exposes the governed data service as MCP tools and resources.

Uses the official MCP Python SDK (``MCPServer``, the v2 name of FastMCP).
The caller's identity comes from an API key in ``GOVERNED_MCP_API_KEY``; with
the stdio transport each MCP client launches its own server process, so one
process serves exactly one principal.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from governed_mcp.graph import Neo4jGraph
from governed_mcp.guardrails import GuardrailViolation
from governed_mcp.policy import AccessDenied, Principal, authenticate
from governed_mcp.service import GovernedDataService, InventoryError, QueryError

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

INSTRUCTIONS = """\
Governed access to synthetic financial datasets, and an inventory of the AI assets
(agents, models, MCP servers and tools) that depend on them.
Data: list_datasets, describe_dataset, then query_dataset with read-only DuckDB SQL that
references dataset names directly. Sensitive columns may be masked and rows filtered by role.
AI assets: list_ai_assets, get_asset, impact_analysis (what depends on a dataset) and
model_lineage (what a model was trained on). Every call is audited.
"""


def _call[T](fn: Callable[[], T]) -> T:
    """Turn governance failures into MCP tool errors the model can read and react to."""
    try:
        return fn()
    except (AccessDenied, GuardrailViolation) as exc:
        raise ToolError(f"Denied: {exc}") from exc
    except QueryError as exc:
        raise ToolError(f"Query failed: {exc}") from exc
    except InventoryError as exc:
        raise ToolError(f"Inventory: {exc}") from exc


def build_server(service: GovernedDataService, principal: Principal) -> MCPServer:
    mcp = MCPServer("governed-data", instructions=INSTRUCTIONS)

    @mcp.tool(annotations=READ_ONLY)
    def list_datasets() -> list[dict[str, Any]]:
        """List the datasets your role can read, with owner and classification."""
        return _call(lambda: service.list_datasets(principal))

    @mcp.tool(annotations=READ_ONLY)
    def describe_dataset(dataset: str) -> dict[str, Any]:
        """Describe a dataset: columns (with classification and whether masked for you),
        owner, row filter applied to you, freshness SLA, upstream and downstream lineage."""
        return _call(lambda: service.describe_dataset(principal, dataset))

    @mcp.tool(annotations=READ_ONLY)
    def query_dataset(sql: str, params: list[Any] | None = None, max_rows: int | None = None) -> dict[str, Any]:
        """Run one read-only SQL SELECT (DuckDB dialect) against governed datasets.

        Reference datasets by name, e.g. `SELECT ticker, sector FROM companies`.
        Use `?` placeholders with `params` for values. Results are capped at the
        server's max_rows and include governance and lineage metadata.
        """
        return _call(lambda: service.query_dataset(principal, sql, params, max_rows))

    @mcp.tool(annotations=READ_ONLY)
    def get_lineage(dataset: str, direction: Literal["upstream", "downstream", "both"] = "both") -> dict[str, Any]:
        """Return the lineage graph (nodes and edges) around a dataset."""
        return _call(lambda: service.get_lineage(principal, dataset, direction))

    @mcp.tool(annotations=READ_ONLY)
    def check_quality(dataset: str) -> dict[str, Any]:
        """Run data quality checks: freshness vs SLA, null rates vs thresholds, schema drift vs catalog."""
        return _call(lambda: service.check_quality(principal, dataset))

    @mcp.tool(annotations=READ_ONLY)
    def list_ai_assets(
        kind: Literal["agent", "model", "mcp_server", "mcp_tool", "dataset", "source"] | None = None,
        risk_tier: Literal["low", "medium", "high"] | None = None,
        include_removed: bool = False,
    ) -> dict[str, Any]:
        """List inventoried AI assets with owner, risk tier, reasons and last-seen time.
        Also reports what changed in the last scan and any unresolved references."""
        return _call(lambda: service.list_ai_assets(principal, kind, risk_tier, include_removed))

    @mcp.tool(annotations=READ_ONLY)
    def get_asset(asset_id: str) -> dict[str, Any]:
        """Full inventory record for one asset, e.g. 'model:esg-risk-classifier' or 'agent:research-assistant'."""
        return _call(lambda: service.get_asset(principal, asset_id))

    @mcp.tool(annotations=READ_ONLY)
    def impact_analysis(dataset: str, include_quality: bool = True) -> dict[str, Any]:
        """Which datasets, models, tools, MCP servers and agents depend on a dataset (transitively),
        who owns them, and the dataset's current quality status. Use before or after a data incident."""
        return _call(lambda: service.impact_analysis(principal, dataset, include_quality))

    @mcp.tool(annotations=READ_ONLY)
    def model_lineage(model: str) -> dict[str, Any]:
        """Upstream lineage of a model: base models, training datasets, root sources,
        and training data flagged as PII, confidential or of unknown provenance."""
        return _call(lambda: service.model_lineage(principal, model))

    @mcp.resource("catalog://datasets", mime_type="application/json")
    def catalog() -> str:
        """The data catalog, filtered to what your role can see."""
        return json.dumps(service.catalog_document(principal), indent=2, default=str)

    @mcp.resource("metrics://prometheus", mime_type="text/plain")
    def metrics() -> str:
        """Server metrics in Prometheus text format."""
        return service.metrics.render()

    @mcp.custom_route("/metrics", methods=["GET"])
    async def metrics_endpoint(request: Request) -> PlainTextResponse:  # HTTP transport only
        return PlainTextResponse(service.metrics.render(), media_type="text/plain; version=0.0.4")

    return mcp


def service_from_env() -> GovernedDataService:
    home = Path(os.environ.get("GOVERNED_MCP_HOME", "."))
    return GovernedDataService.from_paths(
        catalog=os.environ.get("GOVERNED_MCP_CATALOG", home / "catalog" / "catalog.yaml"),
        policies=os.environ.get("GOVERNED_MCP_POLICIES", home / "config" / "policies.yaml"),
        database=os.environ.get("GOVERNED_MCP_DB", home / "data" / "warehouse.duckdb"),
        audit_log=os.environ.get("GOVERNED_MCP_AUDIT_LOG", home / "logs" / "audit.jsonl"),
        inventory=os.environ.get("GOVERNED_MCP_INVENTORY", home / "data" / "inventory.json"),
        graph=Neo4jGraph.from_env() if os.environ.get("GOVERNED_MCP_GRAPH") == "neo4j" else None,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Governed MCP data server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    # stdout carries the MCP protocol on stdio, so logs go to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    service = service_from_env()
    try:
        principal = authenticate(service.policies, os.environ.get("GOVERNED_MCP_API_KEY"))
    except AccessDenied as exc:
        sys.exit(f"Authentication failed: {exc}. Set GOVERNED_MCP_API_KEY.")
    logging.getLogger("governed_mcp").info("serving principal=%s role=%s", principal.name, principal.role_name)

    server = build_server(service, principal)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run("streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
