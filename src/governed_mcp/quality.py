"""Data quality checks: freshness vs SLA, null rates, and schema drift vs the catalog.

Checks run on base tables (not masked views) because they report aggregate
statistics only, never row values.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import duckdb

from governed_mcp.catalog import Dataset


def _as_datetime(value: date | datetime) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime(value.year, value.month, value.day, tzinfo=UTC)


def check_freshness(con: duckdb.DuckDBPyConnection, ds: Dataset, now: datetime | None = None) -> dict:
    if ds.freshness is None:
        return {"status": "skipped", "reason": "no freshness SLA defined"}
    now = now or datetime.now(UTC)
    (latest,) = con.execute(f'SELECT max("{ds.freshness.column}") FROM "{ds.name}"').fetchone()
    if latest is None:
        return {"status": "fail", "reason": "dataset is empty"}
    age_hours = (now - _as_datetime(latest)).total_seconds() / 3600
    return {
        "status": "pass" if age_hours <= ds.freshness.sla_hours else "fail",
        "column": ds.freshness.column,
        "latest": _as_datetime(latest).isoformat(),
        "age_hours": round(age_hours, 1),
        "sla_hours": ds.freshness.sla_hours,
    }


def check_null_rates(con: duckdb.DuckDBPyConnection, ds: Dataset, actual_columns: set[str]) -> dict:
    cols = [c for c in ds.columns if c in actual_columns]
    if not cols:
        return {"status": "skipped", "reason": "no catalog columns present"}
    exprs = ", ".join(f'avg(CASE WHEN "{c}" IS NULL THEN 1.0 ELSE 0.0 END)' for c in cols)
    rates = con.execute(f'SELECT count(*), {exprs} FROM "{ds.name}"').fetchone()
    row_count, values = rates[0], rates[1:]
    failures = {}
    details = {}
    for col, rate in zip(cols, values, strict=True):
        rate = round(float(rate or 0.0), 4)
        details[col] = rate
        if rate > ds.columns[col].max_null_rate:
            failures[col] = {"null_rate": rate, "max_allowed": ds.columns[col].max_null_rate}
    return {
        "status": "fail" if failures else "pass",
        "row_count": row_count,
        "null_rates": details,
        "violations": failures,
    }


def actual_schema(con: duckdb.DuckDBPyConnection, table: str) -> dict[str, str]:
    rows = con.execute(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position",
        [table],
    ).fetchall()
    return {name: dtype.upper() for name, dtype in rows}


def check_schema_drift(ds: Dataset, actual: dict[str, str]) -> dict:
    expected = {name: col.type.upper() for name, col in ds.columns.items()}
    missing = sorted(set(expected) - set(actual))
    unexpected = sorted(set(actual) - set(expected))
    type_changes = {
        c: {"expected": expected[c], "actual": actual[c]}
        for c in sorted(set(expected) & set(actual))
        if expected[c] != actual[c]
    }
    drift = bool(missing or unexpected or type_changes)
    return {
        "status": "fail" if drift else "pass",
        "missing_columns": missing,
        "unexpected_columns": unexpected,
        "type_changes": type_changes,
    }


def run_checks(con: duckdb.DuckDBPyConnection, ds: Dataset, now: datetime | None = None) -> dict[str, Any]:
    actual = actual_schema(con, ds.name)
    if not actual:
        return {"dataset": ds.name, "status": "fail", "checks": {"exists": {"status": "fail"}}}
    checks = {
        "freshness": check_freshness(con, ds, now),
        "null_rates": check_null_rates(con, ds, set(actual)),
        "schema_drift": check_schema_drift(ds, actual),
    }
    failed = [name for name, result in checks.items() if result["status"] == "fail"]
    return {"dataset": ds.name, "status": "fail" if failed else "pass", "failed": failed, "checks": checks}
