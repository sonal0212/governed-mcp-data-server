"""Governed data service: the transport-independent core behind the MCP tools.

Every public method takes the calling ``Principal``, enforces policy, and is
audited and measured exactly once via ``_governed``.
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
from governed_mcp.guardrails import GuardrailViolation, validate_query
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
    ) -> None:
        self.catalog = catalog
        self.policies = policies
        self.engine = engine
        self.audit = audit
        self.metrics = metrics or Metrics()

    @classmethod
    def from_paths(
        cls, catalog: str | Path, policies: str | Path, database: str | Path, audit_log: str | Path
    ) -> GovernedDataService:
        cat = Catalog.load(catalog)
        return cls(cat, PolicyConfig.load(policies), QueryEngine(database, cat), AuditLog(audit_log))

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
