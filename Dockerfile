FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GOVERNED_MCP_HOME=/app

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[neo4j]"

COPY catalog ./catalog
COPY config ./config
COPY inventory ./inventory
RUN useradd --create-home appuser \
    && governed-mcp-seed --db data/warehouse.duckdb \
    && governed-mcp-scan --out data/inventory.json \
    && mkdir -p logs \
    && chown -R appuser /app
USER appuser

EXPOSE 8000
# Supply the caller's key at runtime:
#   docker run -e GOVERNED_MCP_API_KEY=steward-demo-key -p 8000:8000 governed-mcp
CMD ["governed-mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000"]
