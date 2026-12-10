"""Query engine: executes validated SQL against governed DuckDB views.

Each query runs on a fresh in-memory DuckDB connection that
1. attaches the data file READ_ONLY under the ``src`` alias,
2. creates one view per readable dataset (masking + row filters compiled in),
3. disables external file/network access and locks the configuration,
4. runs the query with a row cap and a wall-clock timeout.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from governed_mcp.catalog import Catalog
from governed_mcp.guardrails import GuardrailViolation, ValidatedQuery
from governed_mcp.policy import SOURCE_SCHEMA, Principal, readable_datasets, view_sql


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


class QueryEngine:
    def __init__(self, db_path: str | Path, catalog: Catalog) -> None:
        self.db_path = Path(db_path)
        self.catalog = catalog
        if not self.db_path.exists():
            raise FileNotFoundError(f"database not found: {self.db_path} (run the seed script first)")

    def raw_connection(self) -> duckdb.DuckDBPyConnection:
        """Read-only connection to base tables, for trusted internal checks only."""
        return duckdb.connect(str(self.db_path), read_only=True)

    def governed_connection(self, principal: Principal) -> duckdb.DuckDBPyConnection:
        con = duckdb.connect(":memory:")
        path = str(self.db_path).replace("'", "''")
        con.execute(f"ATTACH '{path}' AS {SOURCE_SCHEMA} (READ_ONLY)")
        for name in readable_datasets(principal, self.catalog):
            con.execute(f'CREATE VIEW "{name}" AS {view_sql(principal, self.catalog.get(name))}')
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        return con

    def execute(
        self,
        principal: Principal,
        query: ValidatedQuery,
        params: list[Any] | None,
        max_rows: int,
        timeout_seconds: float,
    ) -> QueryResult:
        con = self.governed_connection(principal)
        timer = threading.Timer(timeout_seconds, con.interrupt)
        timer.start()
        try:
            cursor = con.execute(query.sql, params or [])
            columns = [d[0] for d in cursor.description or []]
            fetched = cursor.fetchmany(max_rows + 1)
        except duckdb.InterruptException:
            raise GuardrailViolation(f"query exceeded the {timeout_seconds}s timeout") from None
        finally:
            timer.cancel()
            con.close()
        rows = [[_jsonable(v) for v in row] for row in fetched[:max_rows]]
        return QueryResult(columns=columns, rows=rows, truncated=len(fetched) > max_rows)
