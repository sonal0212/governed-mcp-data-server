"""Governed data service: the transport-independent core behind the MCP tools.

Every public method takes the calling ``Principal``, enforces policy, and is
audited and measured exactly once via ``_governed``. Two groups of tools:
governed dataset access (list/describe/query/lineage/quality) and the AI asset
inventory + knowledge graph (list_ai_assets/get_asset/impact_analysis/model_lineage).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from governed_mcp.audit import AuditLog
from governed_mcp.catalog import Catalog, Dataset
from governed_mcp.engine import QueryEngine
from governed_mcp.graph import KnowledgeGraph, NetworkXGraph, graph_elements, impact_analysis, model_lineage
from governed_mcp.guardrails import GuardrailViolation, validate_query
from governed_mcp.inventory import Asset, load_inventory
from governed_mcp.metrics import Metrics
from governed_mcp.policy import (
    AccessDenied,
    PolicyConfig,
    Principal,
    is_masked,
    readable_datasets,
    visible_columns,
)
from governed_mcp.quality import run_checks

log = logging.getLogger("governed_mcp")


class QueryError(Exception):
    """The query passed governance but failed in the database (e.g. bad column)."""


class InventoryError(Exception):
    """The inventory has not been built yet, or the requested asset is not in it."""


class AIRegistry:
    """Read side of the AI asset inventory.

    Re-reads the inventory file when a scan replaces it, so the server needs no
    restart. With the default NetworkX backend the graph is rebuilt from the
    file; with Neo4j the scanner has already synced the graph and it is queried as is.
    """

    def __init__(self, inventory_path: str | Path, graph: KnowledgeGraph | None = None) -> None:
        self.path = Path(inventory_path)
        self._shared_graph = graph
        self._graph: KnowledgeGraph = graph or NetworkXGraph()
        self._doc: dict[str, Any] | None = None
        self._mtime: int | None = None

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            raise InventoryError(f"no inventory at {self.path}; run `governed-mcp-scan` first")
        mtime = self.path.stat().st_mtime_ns
        if mtime != self._mtime:
            self._doc = load_inventory(self.path)
            if self._shared_graph is None:
                self._graph.load(*graph_elements(self._doc["assets"].values()))
            self._mtime = mtime
        return self._doc

    @property
    def graph(self) -> KnowledgeGraph:
        self.load()
        return self._graph


@dataclass
class _Event:
    datasets: list[str] = field(default_factory=list)
    rows: int = 0
    query: str | None = None


class GovernedDataService:
    def __init__(
        self,
        catalog: Catalog,
        policies: PolicyConfig,
        engine: QueryEngine,
        audit: AuditLog,
        metrics: Metrics | None = None,
        registry: AIRegistry | None = None,
    ) -> None:
        self.catalog = catalog
        self.policies = policies
        self.engine = engine
        self.audit = audit
        self.metrics = metrics or Metrics()
        self.registry = registry

    @classmethod
    def from_paths(
        cls,
        catalog: str | Path,
        policies: str | Path,
        database: str | Path,
        audit_log: str | Path,
        inventory: str | Path | None = None,
        graph: KnowledgeGraph | None = None,
    ) -> GovernedDataService:
        cat = Catalog.load(catalog)
        registry = AIRegistry(inventory, graph) if inventory else None
        return cls(cat, PolicyConfig.load(policies), QueryEngine(database, cat), AuditLog(audit_log), registry=registry)

    # -- governance plumbing ------------------------------------------------

    @contextmanager
    def _governed(self, principal: Principal, tool: str, datasets: list[str] | None = None) -> Iterator[_Event]:
        event = _Event(datasets=list(datasets or []))
        decision, reason = "allow", None
        start = time.perf_counter()
        try:
            yield event
        except (AccessDenied, GuardrailViolation) as exc:
            decision, reason = "deny", str(exc)
            event.datasets = event.datasets or getattr(exc, "datasets", [])
            raise
        except Exception as exc:
            decision, reason = "error", f"{type(exc).__name__}: {exc}"
            raise
        finally:
            latency_ms = (time.perf_counter() - start) * 1000
            entry = self.audit.record(
                principal=principal.name,
                role=principal.role_name,
                tool=tool,
                decision=decision,
                datasets=event.datasets,
                rows_returned=event.rows,
                reason=reason,
                latency_ms=latency_ms,
                query=event.query,
            )
            self.metrics.observe(tool, decision, latency_ms, event.rows)
            log.info(json.dumps({k: entry[k] for k in ("principal", "tool", "decision", "datasets", "latency_ms")}))

    def _masked_columns(self, principal: Principal, dataset: str) -> list[str]:
        columns = visible_columns(principal, self.catalog.get(dataset))
        return [name for name, col in columns.items() if is_masked(principal, col)]

    def _readable(self, principal: Principal, name: str) -> Dataset:
        # Same message for "missing" and "forbidden" so callers cannot probe for datasets.
        if name not in self.catalog.datasets or not principal.can_read(name):
            raise AccessDenied(f"dataset '{name}' does not exist or role '{principal.role_name}' may not read it")
        return self.catalog.get(name)

    # -- tools ----------------------------------------------------------------

    def list_datasets(self, principal: Principal) -> list[dict[str, Any]]:
        with self._governed(principal, "list_datasets") as event:
            names = readable_datasets(principal, self.catalog)
            event.datasets = names
            return [
                {
                    "name": n,
                    "description": self.catalog.datasets[n].description,
                    "owner": self.catalog.datasets[n].owner,
                    "classification": self.catalog.datasets[n].classification,
                }
                for n in names
            ]

    def describe_dataset(self, principal: Principal, dataset: str) -> dict[str, Any]:
        with self._governed(principal, "describe_dataset", [dataset]):
            ds = self._readable(principal, dataset)
            grant = principal.grant(dataset)
            columns = []
            for name, col in visible_columns(principal, ds).items():
                masked = is_masked(principal, col)
                columns.append(
                    {
                        "name": name,
                        "type": col.type,
                        "classification": col.classification,
                        "description": col.description,
                        "access": f"masked:{col.mask_strategy}" if masked else "clear",
                    }
                )
            return {
                "name": ds.name,
                "description": ds.description,
                "owner": ds.owner,
                "classification": ds.classification,
                "columns": columns,
                "hidden_columns": len(ds.columns) - len(columns),
                "row_filter": grant.row_filter if grant else None,
                "freshness_sla": ds.freshness.model_dump() if ds.freshness else None,
                "upstreams": ds.upstreams,
                "downstreams": self.catalog.downstreams(ds.name),
                "catalog_version": self.catalog.version,
            }

    def query_dataset(
        self, principal: Principal, sql: str, params: list[Any] | None = None, max_rows: int | None = None
    ) -> dict[str, Any]:
        limits = self.policies.guardrails
        with self._governed(principal, "query_dataset") as event:
            event.query = sql
            query = validate_query(sql, set(readable_datasets(principal, self.catalog)), limits.max_sql_length)
            event.datasets = sorted(query.datasets)
            row_cap = min(max_rows or limits.max_rows, limits.max_rows)
            try:
                result = self.engine.execute(principal, query, params, row_cap, limits.timeout_seconds)
            except GuardrailViolation:
                raise
            except Exception as exc:  # duckdb errors: surface the message, not a stack trace
                raise QueryError(str(exc).splitlines()[0]) from exc
            event.rows = len(result.rows)
            masked = {ds: self._masked_columns(principal, ds) for ds in event.datasets}
            return {
                "columns": result.columns,
                "rows": result.rows,
                "row_count": len(result.rows),
                "truncated": result.truncated,
                "governance": {
                    "datasets": event.datasets,
                    "masked_columns": {k: v for k, v in masked.items() if v},
                    "row_filters": {
                        ds: principal.grant(ds).row_filter for ds in event.datasets if principal.grant(ds).row_filter
                    },
                    "max_rows": row_cap,
                },
                "lineage": {ds: self.catalog.get(ds).upstreams for ds in event.datasets},
                "catalog_version": self.catalog.version,
            }

    def get_lineage(
        self, principal: Principal, dataset: str, direction: Literal["upstream", "downstream", "both"] = "both"
    ) -> dict[str, Any]:
        with self._governed(principal, "get_lineage", [dataset]):
            self._readable(principal, dataset)
            graph = self.catalog.lineage(dataset, direction)
            for node in graph["nodes"]:
                if node["kind"] == "dataset":
                    node["accessible"] = principal.can_read(node["id"])
            return graph

    def check_quality(self, principal: Principal, dataset: str) -> dict[str, Any]:
        with self._governed(principal, "check_quality", [dataset]):
            ds = self._readable(principal, dataset)
            con = self.engine.raw_connection()
            try:
                return run_checks(con, ds)
            finally:
                con.close()

    def catalog_document(self, principal: Principal) -> dict[str, Any]:
        """The catalog as seen by ``principal``: readable datasets with visible columns only."""
        with self._governed(principal, "read_catalog") as event:
            names = readable_datasets(principal, self.catalog)
            event.datasets = names
            return {
                "version": self.catalog.version,
                "datasets": {
                    n: {
                        "description": self.catalog.datasets[n].description,
                        "owner": self.catalog.datasets[n].owner,
                        "classification": self.catalog.datasets[n].classification,
                        "upstreams": self.catalog.datasets[n].upstreams,
                        "columns": {
                            c: {"type": col.type, "classification": col.classification}
                            for c, col in visible_columns(principal, self.catalog.datasets[n]).items()
                        },
                    }
                    for n in names
                },
            }

    # -- AI asset inventory and knowledge graph ------------------------------------

    def _registry(self, principal: Principal) -> AIRegistry:
        if not principal.role.ai_inventory:
            raise AccessDenied(f"role '{principal.role_name}' may not read the AI asset inventory")
        if self.registry is None:
            raise InventoryError("the AI asset inventory is not configured")
        return self.registry

    def _mark_access(self, principal: Principal, entry: dict[str, Any]) -> dict[str, Any]:
        """Dataset entries say whether the caller may read them (as get_lineage does)."""
        kind, _, name = entry["id"].partition(":")
        if kind == "dataset":
            entry["accessible"] = principal.can_read(name)
        return entry

    def list_ai_assets(
        self,
        principal: Principal,
        kind: str | None = None,
        risk_tier: str | None = None,
        include_removed: bool = False,
    ) -> dict[str, Any]:
        with self._governed(principal, "list_ai_assets"):
            doc = self._registry(principal).load()
            assets: list[Asset] = [
                a
                for a in sorted(doc["assets"].values(), key=lambda a: a.id)
                if (kind is None or a.kind == kind)
                and (risk_tier is None or a.risk_tier == risk_tier)
                and (include_removed or a.status == "active")
            ]
            fields = {"id", "kind", "owner", "risk_tier", "risk_reasons", "status", "first_seen", "last_seen"}
            return {
                "scanned_at": doc["scanned_at"],
                "changes_in_last_scan": doc["changes"],
                "warnings": doc["warnings"],
                "count": len(assets),
                "assets": [self._mark_access(principal, a.model_dump(include=fields)) for a in assets],
            }

    def get_asset(self, principal: Principal, asset_id: str) -> dict[str, Any]:
        with self._governed(principal, "get_asset") as event:
            asset = self._registry(principal).load()["assets"].get(asset_id)
            if asset is None:
                raise InventoryError(f"unknown asset '{asset_id}' (ids look like 'model:esg-risk-classifier')")
            if asset.kind == "dataset":
                event.datasets = [asset.name]
                self._readable(principal, asset.name)
            return self._mark_access(principal, asset.model_dump())

    def impact_analysis(self, principal: Principal, dataset: str, include_quality: bool = True) -> dict[str, Any]:
        dataset = dataset.removeprefix("dataset:")
        with self._governed(principal, "impact_analysis", [dataset]):
            registry = self._registry(principal)
            ds = self._readable(principal, dataset)
            result = impact_analysis(registry.graph, f"dataset:{dataset}")
            for entry in result["affected"].get("dataset", []):
                self._mark_access(principal, entry)
            if include_quality:
                con = self.engine.raw_connection()
                try:
                    checks = run_checks(con, ds)
                finally:
                    con.close()
                result["quality"] = {"status": checks["status"], "failed": checks.get("failed", [])}
            return result

    def model_lineage(self, principal: Principal, model: str) -> dict[str, Any]:
        model_id = f"model:{model.removeprefix('model:')}"
        with self._governed(principal, "model_lineage") as event:
            graph = self._registry(principal).graph
            node = graph.node(model_id)
            if node is None or node.get("kind") != "model":
                raise InventoryError(f"unknown model '{model_id}'")
            result = model_lineage(graph, model_id)
            for entry in result["training_datasets"]:
                self._mark_access(principal, entry)
            event.datasets = [d["id"].partition(":")[2] for d in result["training_datasets"]]
            return result
