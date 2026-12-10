# governed-mcp-data-server

[![CI](https://github.com/sonal0212/governed-mcp-data-server/actions/workflows/ci.yml/badge.svg)](https://github.com/sonal0212/governed-mcp-data-server/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

An MCP server that does two related jobs:

1. **Distributes data to AI agents under governance.** Agents query financial datasets through MCP tools. Every call is authenticated to a role, limited to granted datasets, columns and rows, PII-masked, SQL-checked and audited.
2. **Keeps an inventory and knowledge graph of the AI assets that use that data.** A scanner discovers agents, models, MCP servers and tools, classifies their risk and records owners and last-seen times. A graph links them to the datasets they read or were trained on, so you can ask "which agents are affected if `esg_scores` is broken?" or "what was this model trained on?".

Everything runs offline. All data and manifests are synthetic.

## How it fits together

```mermaid
flowchart LR
    subgraph Discovery["governed-mcp-scan (batch job)"]
        M["Agent / model / MCP server<br/>manifests (YAML)"]
        CFG["MCP client configs<br/>claude_desktop_config.json, .mcp.json"]
        CAT["Data catalog<br/>catalog.yaml"]
        SC["scan → classify risk → reconcile<br/>inventory.py, risk.py"]
        M & CFG & CAT --> SC
    end

    INV[("data/inventory.json<br/>assets, owners, risk,<br/>first/last seen")]
    NEO[("Neo4j<br/>(optional)")]
    SC --> INV
    SC -. "--neo4j" .-> NEO

    subgraph Server["MCP server (server.py → service.py)"]
        RBAC["RBAC · masking · row filters<br/>SQL guardrails · audit"]
        DT["Data tools<br/>list/describe/query_dataset,<br/>get_lineage, check_quality"]
        AT["AI asset tools<br/>list_ai_assets, get_asset,<br/>impact_analysis, model_lineage"]
        KG["Knowledge graph<br/>NetworkX (default) or Neo4j"]
        RBAC --- DT & AT
        AT --> KG
    end

    Agent["AI client<br/>(MCP Inspector, desktop client, IDE)"] -- "stdio / Streamable HTTP" --> RBAC
    DT --> DB[("DuckDB warehouse<br/>read-only")]
    INV --> KG
    NEO -.-> KG
```

### The knowledge graph

Edges point from the dependent asset to what it depends on:

```mermaid
flowchart LR
    A[agent] -- USES --> T[mcp_tool]
    A -- USES --> MO[model]
    S[mcp_server] -- EXPOSES --> T
    T -- READS --> D[dataset]
    MO -- TRAINED_ON --> D
    MO -- DERIVED_FROM --> MO2[base model]
    D -- DERIVED_FROM --> D2[dataset]
    D -- DERIVED_FROM --> SRC[source]
    A & MO & S & D -- OWNED_BY --> O[owner]
```

- **Impact analysis** walks edges *backwards* from a dataset: derived datasets, models trained on them, tools reading them, servers exposing those tools, agents using any of them, and the owners to notify.
- **Model lineage** walks `TRAINED_ON` and `DERIVED_FROM` *forwards* from a model: base models, training datasets (direct and upstream), and root sources, flagging PII, confidential or uncatalogued training data.

## What the scanner does

| Step | Detail |
|---|---|
| Discover | Manifests in `inventory/manifests/` (`kind: agent \| model \| mcp_server`, validated by pydantic). MCP client configs under `inventory/mcp_configs/` (any `mcpServers` JSON). Datasets and sources from `catalog/catalog.yaml`. |
| Detect shadow servers | A server found in a client config but with no manifest is recorded as `registered: false`, no owner, medium risk. Only the launch command and env var *names* are stored, never env values. |
| Classify | Risk tier from what an asset can reach: unmasked PII or a write-capable tool → **high**; PII behind policy masking, confidential data, an external model provider, an unregistered dependency or no owner → **medium**; otherwise **low**. Each tier comes with human-readable reasons. |
| Reconcile | Compares with the previous inventory: sets `first_seen` / `last_seen`, reports `new`, `changed` (content fingerprint) and `removed` assets. Removed assets stay as tombstones. |
| Warn | References to unknown assets (for example a model trained on a dataset not in the catalog) are reported and kept in the graph as `registered: false` placeholder nodes. |

Run it on a schedule (cron, Airflow, a Kubernetes CronJob) to keep the inventory current. The server re-reads the inventory file when it changes, so no restart is needed.

## Quickstart

Requires Python 3.12+.

```bash
git clone https://github.com/sonal0212/governed-mcp-data-server.git
cd governed-mcp-data-server
python -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

python -m governed_mcp.seed            # synthetic warehouse -> data/warehouse.duckdb
python -m governed_mcp.inventory       # scan -> data/inventory.json  (also: governed-mcp-scan)
pytest                                 # 98 passed, 1 skipped (Neo4j), offline
```

Scan output:

```text
agent         4   high=2 medium=1 low=1
model         4   high=1 medium=2 low=1
mcp_server    4   high=1 medium=3 low=0
mcp_tool     11   high=1 medium=2 low=8
dataset       5   high=2 medium=0 low=3
source        4   high=0 medium=0 low=4
new       32  agent:credit-monitor, agent:esg-screening-agent, ...
changed    0
removed    0
warning: model:earnings-summarizer TRAINED_ON unknown asset dataset:analyst_call_transcripts
```

After deleting one agent manifest, adding another and changing a model's training data, a re-scan reports:

```text
new        1  agent:pricing-bot
changed    1  model:credit-signal-xgb
removed    1  agent:credit-monitor
```

To scan real client configs, pass them explicitly, e.g. `governed-mcp-scan --mcp-configs ~/.cursor/mcp.json path/to/repo/.mcp.json`.

### Run the server and connect with MCP Inspector

The caller's identity comes from `GOVERNED_MCP_API_KEY` (demo keys below).

```bash
# macOS / Linux
GOVERNED_MCP_API_KEY=steward-demo-key python -m governed_mcp.server --transport streamable-http
```

```powershell
# Windows PowerShell
$env:GOVERNED_MCP_API_KEY = "steward-demo-key"
python -m governed_mcp.server --transport streamable-http
```

Then, in a second terminal (requires Node.js):

```bash
npx @modelcontextprotocol/inspector
```

In the Inspector UI set **Transport Type: Streamable HTTP**, **URL: `http://127.0.0.1:8000/mcp`**, and click **Connect**. Use `--port` if 8000 is taken.

Opening `http://127.0.0.1:8000/mcp` in a browser returns `{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Bad Request: Missing session ID"}}`. That is expected: the endpoint speaks the MCP protocol, and a plain browser GET carries no MCP session. Prometheus metrics are on `http://127.0.0.1:8000/metrics`.

For desktop clients that launch servers over stdio, see [examples/claude_desktop_config.json](examples/claude_desktop_config.json).

| API key | Principal | Role | Data access | AI inventory |
|---|---|---|---|---|
| `analyst-demo-key` | alice | `analyst` | companies, fundamentals, prices, valuations; PII and LEI masked | yes |
| `emea-demo-key` | emil | `emea_analyst` | EMEA rows only; contact columns removed | no |
| `esg-demo-key` | esme | `esg_researcher` | companies and ESG scores; PII masked | no |
| `steward-demo-key` | stewart | `data_steward` | everything, unmasked | yes |

Keys are for local use only; `config/policies.yaml` stores only their SHA-256 hashes.

### Neo4j backend (optional)

```bash
docker compose up --build      # Neo4j + server; the server container scans and syncs the graph on start
# Neo4j Browser: http://localhost:7474  (neo4j / neo4j-demo-password)
```

Without Docker: `pip install -e ".[neo4j]"`, run a Neo4j 5 server, then

```bash
export NEO4J_URI=bolt://localhost:7687 NEO4J_USER=neo4j NEO4J_PASSWORD=neo4j-demo-password
governed-mcp-scan --neo4j                                   # upsert nodes/edges with Cypher MERGE
GOVERNED_MCP_GRAPH=neo4j GOVERNED_MCP_API_KEY=steward-demo-key governed-mcp --transport streamable-http
pytest tests/test_neo4j.py                                  # same assertions as the NetworkX backend
```

Example Cypher once synced:

```cypher
MATCH (a:Agent)-[:USES|EXPOSES|READS|TRAINED_ON|DERIVED_FROM*1..]->(d:Dataset {name: 'esg_scores'})
RETURN DISTINCT a.name
```

## MCP tools

All tools are annotated read-only, enforce the caller's role and write one audit record per call (including denials).

| Tool | Purpose |
|---|---|
| `list_datasets`, `describe_dataset` | Datasets the role can read, with columns, classification, masking, owner, SLA |
| `query_dataset` | One read-only SQL `SELECT` over governed views (masking and row filters built in) |
| `get_lineage` | Dataset-to-dataset lineage from the catalog |
| `check_quality` | Freshness, null rates and schema drift |
| `list_ai_assets` | Inventory, filterable by `kind` and `risk_tier`, with the last scan's changes and warnings |
| `get_asset` | Full record for one asset |
| `impact_analysis` | Everything that depends on a dataset, owners to notify, and the dataset's current quality status |
| `model_lineage` | A model's base models, training data and sources, with sensitive data flagged |

Access rules for the AI asset tools: the role needs `ai_inventory: true`; `impact_analysis` and `get_asset` on a dataset also require read access to that dataset; dataset entries in results carry `accessible: true/false`, so an analyst learns a dependency exists without gaining access to it.

## Example outputs

From a live session with the steward key (trimmed where marked).

**`list_ai_assets {"kind": "agent"}`**

```json
{
  "scanned_at": "2026-12-10T17:30:27.948990+00:00",
  "warnings": ["model:earnings-summarizer TRAINED_ON unknown asset dataset:analyst_call_transcripts"],
  "count": 4,
  "assets": [
    {"id": "agent:credit-monitor", "owner": "quant-platform@example.com", "risk_tier": "low", "risk_reasons": []},
    {"id": "agent:esg-screening-agent", "owner": "esg-research@example.com", "risk_tier": "high",
     "risk_reasons": ["PII, unmasked: dataset:companies, dataset:esg_scores",
                      "confidential data: dataset:companies, dataset:esg_scores",
                      "external model provider: model:news-embedder"]},
    {"id": "agent:report-publisher", "owner": "comms-platform@example.com", "risk_tier": "high",
     "risk_reasons": ["write-capable tool: mcp_tool:cms-publisher/publish_report",
                      "external model provider: model:earnings-summarizer",
                      "depends on unregistered asset: dataset:analyst_call_transcripts"]},
    {"id": "agent:research-assistant", "owner": "equity-research-ai@example.com", "risk_tier": "medium",
     "risk_reasons": ["PII, masked by policy: dataset:companies, dataset:esg_scores",
                      "external model provider: model:earnings-summarizer",
                      "depends on unregistered asset: dataset:analyst_call_transcripts"]}
  ]
}
```

`research-assistant` and `esg-screening-agent` both reach PII. The first only reaches it through the governed-data server, which masks it, so it is medium. The second also uses a model trained directly on the PII datasets, so it is high.

**`impact_analysis {"dataset": "esg_scores"}`** (some fields and edges trimmed)

```json
{
  "dataset": "dataset:esg_scores",
  "affected": {
    "agent": [
      {"id": "agent:esg-screening-agent", "owner": "esg-research@example.com", "risk_tier": "high"},
      {"id": "agent:research-assistant", "owner": "equity-research-ai@example.com", "risk_tier": "medium"}
    ],
    "mcp_server": [{"id": "mcp_server:governed-data", "owner": "data-governance@example.com", "risk_tier": "medium"}],
    "mcp_tool": [
      {"id": "mcp_tool:governed-data/check_quality", "risk_tier": "medium"},
      {"id": "mcp_tool:governed-data/query_dataset", "risk_tier": "medium"}
    ],
    "model": [{"id": "model:esg-risk-classifier", "owner": "esg-research@example.com", "risk_tier": "high"}]
  },
  "affected_count": 6,
  "notify_owners": ["data-governance@example.com", "equity-research-ai@example.com", "esg-research@example.com"],
  "edges": [
    {"from": "agent:esg-screening-agent", "rel": "USES", "to": "model:esg-risk-classifier"},
    {"from": "model:esg-risk-classifier", "rel": "TRAINED_ON", "to": "dataset:esg_scores"},
    "..."
  ],
  "quality": {"status": "fail", "failed": ["freshness"]}
}
```

**`model_lineage {"model": "esg-risk-classifier"}`** (trimmed)

```json
{
  "model": "model:esg-risk-classifier",
  "upstream_models": [{"id": "model:news-embedder", "owner": "ml-platform@example.com", "risk_tier": "medium"}],
  "training_datasets": [
    {"id": "dataset:companies", "direct": true, "classification": "internal", "accessible": true,
     "pii_columns": ["ir_contact_email", "ir_contact_phone"], "confidential_columns": ["lei"]},
    {"id": "dataset:esg_scores", "direct": true, "classification": "confidential", "accessible": true,
     "pii_columns": ["analyst_email"], "confidential_columns": ["environmental", "social", "governance", "esg_score"]}
  ],
  "sources": ["source:vendor.esg_research", "source:vendor.reference_data"],
  "flagged_training_data": [
    {"id": "dataset:companies", "reasons": ["pii: ir_contact_email, ir_contact_phone", "confidential: lei"]},
    {"id": "dataset:esg_scores", "reasons": ["pii: analyst_email", "confidential: environmental, social, governance, esg_score"]}
  ]
}
```

**Denial** (as `emea_analyst`): `list_ai_assets` → tool error `Denied: role 'emea_analyst' may not read the AI asset inventory`, recorded in `logs/audit.jsonl` with `decision: "deny"`.

The data tools work as before, for example `query_dataset {"sql": "SELECT ticker, ir_contact_email FROM companies LIMIT 2"}` as `analyst` returns `j***@...` style masked emails plus a `governance` and `lineage` block. See [docs/governance.md](docs/governance.md).

## Design decisions and trade-offs

- **Manifests plus discovery, not discovery alone.** A config file tells you a server exists, not who owns it, what its tools write or what a model was trained on. Owners declare that in manifests; discovery finds what was never declared. The gap between the two (unregistered servers, uncatalogued training data) is the useful output.
- **Risk from reachability, with lineage kept separate.** An asset's risk comes from what it can *access* (tools, models, datasets read or trained on). Dataset-to-dataset lineage is not access, so `fundamentals` deriving from `companies` does not make it a PII dataset. Impact analysis does follow lineage, because a bad upstream breaks derived data.
- **Masking is credited explicitly.** PII reached only through a `policy_enforced` server is medium, not high. That is the point of governed access, and it is visible in the reasons.
- **Rules in code, not a policy engine.** Eight short rules in `risk.py`. A real deployment with many teams would move them to OPA/Cedar or a rules table.
- **JSON inventory file.** Atomic writes, easy to diff and read in a review. A shared deployment would use a table (Postgres, or a catalog such as DataHub / OpenMetadata) with history.
- **NetworkX by default, Neo4j optional.** Both implement the same five methods (`load`, `node`, `dependents`, `dependencies`, `edges_among`), and the impact and lineage queries are written once against that interface. NetworkX keeps tests and the demo offline; Neo4j is there for scale, ad-hoc Cypher and sharing the graph with other tools. Neo4j sync is a full upsert per scan, which is fine for thousands of assets, not millions of edges.
- **Governance enforced in views.** For data access, role policy compiles into per-request DuckDB views, so joins, CTEs and filters all see masked, filtered data. SQL is validated on the AST (sqlglot), then run read-only with external access disabled, a row cap and a timeout.
- **One principal per process.** Identity is fixed at startup from an API key. Per-request OAuth identity over HTTP is the next step; the service layer already takes the principal on every call.

## Limitations

- Discovery covers files the scanner is pointed at. It does not crawl machines, query model registries (MLflow, SageMaker) or connect to MCP servers to list their tools; tools come from manifests. A test checks that this server's own manifest matches its real tool list.
- Classification is dataset-level, not column-level: a model trained on two non-PII columns of `companies` is still flagged as touching PII.
- Impact analysis over-approximates for generic tools: `query_dataset` can read every catalog dataset, so any agent using it appears as affected even if its role cannot read the dataset.
- Matching a config entry to a manifest is by server name.
- The Neo4j backend shares the NetworkX test assertions, run by a separate CI job against a Neo4j service container; locally that test skips unless `NEO4J_URI` is set. `docker-compose.yml` is provided but was not exercised on the development machine.
- The audit hash chain is tamper-evident, not tamper-proof.

## Project layout

```
catalog/catalog.yaml          datasets, columns, classification, owners, lineage, SLAs
config/policies.yaml          roles, grants, row filters, ai_inventory permission, API-key hashes
inventory/manifests/          synthetic agent, model and MCP server manifests
inventory/mcp_configs/        synthetic MCP client configs (desktop client, .mcp.json)
src/governed_mcp/
  inventory.py                discovery, reconciliation, inventory file, governed-mcp-scan CLI
  risk.py                     risk tier rules
  graph.py                    knowledge graph (NetworkX, Neo4j), impact analysis, model lineage
  server.py                   MCP tools and resources, CLI entry point
  service.py                  RBAC + audit around every tool
  policy.py, guardrails.py, engine.py, catalog.py, quality.py, audit.py, metrics.py, seed.py
tests/                        pytest suite (offline); test_neo4j.py is optional
docs/                         architecture.md, ai-inventory.md, governance.md
Dockerfile, docker-compose.yml, Makefile, .github/workflows/ci.yml
```

## Testing

```bash
pytest                           # 98 passed, 1 skipped
ruff check . && ruff format --check .
```

Covers discovery (every source kind, shadow servers, secrets not stored, unknown references), re-scan change detection, risk rules, graph queries, RBAC and audit on the new tools, the MCP surface end to end, and the original data-governance suite (RBAC, masking, SQL guardrails, audit chain, lineage, quality).

## License

[MIT](LICENSE) © Sonal Singh
