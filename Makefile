# Unix-style shells. On Windows, run the equivalent commands shown in the README.
PY ?= .venv/bin/python
KEY ?= analyst-demo-key

.PHONY: install seed run run-http inspect test lint format docker

install:
	python3 -m venv .venv
	$(PY) -m pip install -e ".[dev]"

seed:
	$(PY) -m governed_mcp.seed --db data/warehouse.duckdb

run:  # stdio transport, as launched by Claude Desktop
	GOVERNED_MCP_API_KEY=$(KEY) $(PY) -m governed_mcp.server

run-http:  # streamable HTTP on :8000, Prometheus metrics on /metrics
	GOVERNED_MCP_API_KEY=$(KEY) $(PY) -m governed_mcp.server --transport streamable-http

inspect:  # MCP Inspector UI (requires Node.js)
	GOVERNED_MCP_API_KEY=$(KEY) npx @modelcontextprotocol/inspector $(PY) -m governed_mcp.server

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
