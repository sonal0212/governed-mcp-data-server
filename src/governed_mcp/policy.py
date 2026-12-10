"""Access policy: roles, API-key authentication, column masking and row filters.

Governance is enforced by compiling each role's policy into SQL views. A caller
never queries base tables; it queries a view per dataset that already
- omits denied columns,
- masks sensitive columns the role may not see in clear, and
- applies the role's row filter.
So every query path (joins, aggregates, CTEs) inherits the same controls.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from governed_mcp.catalog import Catalog, Classification, Column, Dataset, MaskStrategy

SOURCE_SCHEMA = "src"  # alias under which the raw database is attached


class AccessDenied(Exception):
    """Raised when a principal is not allowed to perform an action."""


class DatasetGrant(BaseModel):
    row_filter: str | None = None
    deny_columns: list[str] = Field(default_factory=list)


class Role(BaseModel):
    description: str = ""
    unmask: list[Classification] = Field(default_factory=list)
    datasets: dict[str, DatasetGrant] | Literal["*"]
    ai_inventory: bool = False  # may read the AI asset inventory and knowledge graph


class ApiKey(BaseModel):
    sha256: str
    principal: str
    role: str


class Guardrails(BaseModel):
    max_rows: int = 500
    timeout_seconds: float = 5.0
    max_sql_length: int = 4000


class PolicyConfig(BaseModel):
    guardrails: Guardrails = Field(default_factory=Guardrails)
    roles: dict[str, Role]
    api_keys: list[ApiKey] = Field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path) -> PolicyConfig:
        return cls.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


@dataclass(frozen=True)
class Principal:
    name: str
    role_name: str
    role: Role

    def grant(self, dataset: str) -> DatasetGrant | None:
        if self.role.datasets == "*":
            return DatasetGrant()
        return self.role.datasets.get(dataset)

    def can_read(self, dataset: str) -> bool:
        return self.grant(dataset) is not None


def authenticate(config: PolicyConfig, api_key: str | None) -> Principal:
    """Resolve an API key to a principal. Keys are compared by SHA-256 hash."""
    if not api_key:
        raise AccessDenied("missing API key")
    digest = hashlib.sha256(api_key.encode()).hexdigest()
    for entry in config.api_keys:
        if hmac.compare_digest(entry.sha256, digest):
            if entry.role not in config.roles:
                raise AccessDenied(f"role '{entry.role}' is not defined")
            return Principal(entry.principal, entry.role, config.roles[entry.role])
    raise AccessDenied("invalid API key")


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def mask_expression(column: str, strategy: MaskStrategy) -> str:
    """SQL expression that masks ``column`` in DuckDB, preserving NULLs."""
    col = _quote(column)
    match strategy:
        case "email":  # jane.doe@acme.com -> j***@acme.com
            return f"regexp_replace(CAST({col} AS VARCHAR), '^(.)[^@]*(@.*)$', '\\1***\\2')"
        case "phone":  # +44 20 7946 0123 -> ***-0123
            return f"CASE WHEN {col} IS NULL THEN NULL ELSE '***-' || right(CAST({col} AS VARCHAR), 4) END"
        case "hash":  # stable pseudonym: joins and group-bys still work
            return f"CASE WHEN {col} IS NULL THEN NULL ELSE 'h_' || left(md5(CAST({col} AS VARCHAR)), 12) END"
        case "redact":
            return f"CASE WHEN {col} IS NULL THEN NULL ELSE '[REDACTED]' END"


def visible_columns(principal: Principal, dataset: Dataset) -> dict[str, Column]:
    grant = principal.grant(dataset.name)
    if grant is None:
        return {}
    return {n: c for n, c in dataset.columns.items() if n not in grant.deny_columns}


def is_masked(principal: Principal, column: Column) -> bool:
    return column.is_sensitive and column.classification not in principal.role.unmask


def view_sql(principal: Principal, dataset: Dataset) -> str:
    """Compile the governed view a principal sees for ``dataset``."""
    grant = principal.grant(dataset.name)
    if grant is None:
        raise AccessDenied(f"role '{principal.role_name}' has no access to '{dataset.name}'")
    select = []
    for name, column in visible_columns(principal, dataset).items():
        strategy = column.mask_strategy
        if is_masked(principal, column) and strategy:
            select.append(f"{mask_expression(name, strategy)} AS {_quote(name)}")
        else:
            select.append(_quote(name))
    sql = f"SELECT {', '.join(select)} FROM {SOURCE_SCHEMA}.{_quote(dataset.name)}"
    if grant.row_filter:
        sql += f" WHERE {grant.row_filter}"
    return sql


def readable_datasets(principal: Principal, catalog: Catalog) -> list[str]:
    return [name for name in catalog.datasets if principal.can_read(name)]
