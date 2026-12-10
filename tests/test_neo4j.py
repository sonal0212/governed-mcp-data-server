"""Optional: runs only when NEO4J_URI points at a reachable Neo4j (see docker-compose.yml).

docker compose up -d neo4j
NEO4J_URI=bolt://localhost:7687 pytest tests/test_neo4j.py
"""

import os

import pytest

pytest.importorskip("neo4j", reason="install the neo4j extra: pip install -e '.[neo4j]'")
if not os.environ.get("NEO4J_URI"):
    pytest.skip("NEO4J_URI not set", allow_module_level=True)

from governed_mcp.graph import Neo4jGraph, graph_elements
from governed_mcp.inventory import load_inventory
from test_knowledge_graph import check_backend


def test_neo4j_backend_matches_networkx(inventory_path):
    try:
        kg = Neo4jGraph.from_env()
    except Exception as exc:  # server not running: skip rather than fail an offline run
        pytest.skip(f"Neo4j not reachable: {exc}")
    try:
        kg.load(*graph_elements(load_inventory(inventory_path)["assets"].values()))
        kg.load(*graph_elements(load_inventory(inventory_path)["assets"].values()))  # idempotent upsert
        check_backend(kg)
    finally:
        kg.close()
