# Unix-style shells. On Windows, run the equivalent commands shown in the README.
PY ?= .venv/bin/python
KEY ?= analyst-demo-key

.PHONY: install seed scan run run-http inspect test lint format docker neo4j

install:
	python3 -m venv .venv
	$(PY) -m pip install -e ".[dev]"

seed:
	$(PY) -m governed_mcp.seed --db data/warehouse.duckdb

scan:  # discover AI assets -> data/inventory.json
	$(PY) -m governed_mcp.inventory

run:  # stdio transport, as launched by Claude Desktop
	GOVERNED_MCP_API_KEY=$(KEY) $(PY) -m governed_mcp.server

run-http:  # streamable HTTP on :8000, Prometheus metrics on /metrics
	GOVERNED_MCP_API_KEY=$(KEY) $(PY) -m governed_mcp.server --transport streamable-http

inspect:  # MCP Inspector UI (requires Node.js); then connect to http://127.0.0.1:8000/mcp (make run-http)
	npx @modelcontextprotocol/inspector

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .
	$(PY) -m ruff format --check .

format:
	$(PY) -m ruff format .
	$(PY) -m ruff check --fix .

docker:
	docker build -t governed-mcp .

neo4j:  # server + Neo4j graph backend
	docker compose up --build
