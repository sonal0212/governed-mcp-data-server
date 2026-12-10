"""Static SQL guardrails, applied before a query ever reaches the database.

The query is parsed (not pattern-matched) with sqlglot, and must be:
- a single statement,
- a read-only query (SELECT / UNION / CTE), with no DDL, DML or commands inside,
- referencing only plain, unqualified dataset names (no schemas, files or table functions),
- referencing only datasets the caller is allowed to read.

Runtime limits (row cap, timeout, no external file/network access) are enforced
by the query engine as a second layer.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.Command,
    exp.Copy,
    exp.Pragma,
    exp.Set,
    exp.Use,
    exp.Attach,
    exp.Detach,
    exp.Into,
    exp.LoadData,
)


class GuardrailViolation(Exception):
    """Raised when a query breaks a guardrail. ``datasets`` names what was attempted, for the audit log."""

    def __init__(self, message: str, datasets: list[str] | None = None) -> None:
        super().__init__(message)
        self.datasets = datasets or []


@dataclass(frozen=True)
class ValidatedQuery:
    sql: str
    datasets: frozenset[str]


def validate_query(sql: str, allowed: set[str], max_length: int = 4000) -> ValidatedQuery:
    """Validate ``sql`` and return the datasets it touches, or raise GuardrailViolation."""
    if not sql or not sql.strip():
        raise GuardrailViolation("empty query")
    if len(sql) > max_length:
        raise GuardrailViolation(f"query exceeds {max_length} characters")

    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except ParseError as exc:
        raise GuardrailViolation(f"could not parse SQL: {exc.errors[0]['description']}") from None
    if len(statements) != 1:
        raise GuardrailViolation("exactly one statement is allowed")
    tree = statements[0]

    if not isinstance(tree, exp.Query):
        raise GuardrailViolation(f"only read-only SELECT queries are allowed, got {tree.key.upper()}")
    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODES):
            raise GuardrailViolation(f"forbidden operation: {node.key.upper()}")

    cte_names = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    touched: set[str] = set()
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise GuardrailViolation("table functions and file reads are not allowed")
        if table.args.get("db") or table.args.get("catalog"):
            raise GuardrailViolation(
                f"qualified name '{table.sql(dialect='duckdb')}' is not allowed; use dataset names"
            )
        if table.name in cte_names:
            continue
        if table.name not in allowed:
            raise GuardrailViolation(f"dataset '{table.name}' is not available to this role", [table.name])
        touched.add(table.name)

    if not touched:
        raise GuardrailViolation("query must read from at least one dataset")
    return ValidatedQuery(sql=sql.strip().rstrip(";"), datasets=frozenset(touched))
