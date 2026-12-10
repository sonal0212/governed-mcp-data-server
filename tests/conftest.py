from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from governed_mcp.catalog import Catalog
from governed_mcp.inventory import scan
from governed_mcp.policy import PolicyConfig, Principal, authenticate
from governed_mcp.seed import seed
from governed_mcp.service import GovernedDataService

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "catalog" / "catalog.yaml"
POLICIES = ROOT / "config" / "policies.yaml"
MANIFESTS = ROOT / "inventory" / "manifests"
MCP_CONFIGS = sorted((ROOT / "inventory" / "mcp_configs").rglob("*.json"))

DEMO_KEYS = {
    "analyst": "analyst-demo-key",
    "emea_analyst": "emea-demo-key",
    "esg_researcher": "esg-demo-key",
    "data_steward": "steward-demo-key",
}


@pytest.fixture(scope="session")
def warehouse(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One small seeded warehouse shared by the whole run (tests only read it)."""
    path = tmp_path_factory.mktemp("data") / "warehouse.duckdb"
    return seed(path, as_of=datetime.now(UTC).date(), n_companies=20, n_days=30)


@pytest.fixture(scope="session")
def inventory_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The sample manifests and MCP configs scanned once (tests only read it)."""
    path = tmp_path_factory.mktemp("inventory") / "inventory.json"
    scan(MANIFESTS, MCP_CONFIGS, CATALOG, path)
    return path


@pytest.fixture(scope="session")
def catalog() -> Catalog:
    return Catalog.load(CATALOG)


@pytest.fixture(scope="session")
def policies() -> PolicyConfig:
    return PolicyConfig.load(POLICIES)


@pytest.fixture
def service(warehouse: Path, inventory_path: Path, tmp_path: Path) -> GovernedDataService:
    return GovernedDataService.from_paths(CATALOG, POLICIES, warehouse, tmp_path / "audit.jsonl", inventory_path)


@pytest.fixture
def principal(policies: PolicyConfig):
    def _principal(role: str) -> Principal:
        return authenticate(policies, DEMO_KEYS[role])

    return _principal
