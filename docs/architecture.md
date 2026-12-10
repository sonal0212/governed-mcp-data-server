# Architecture

## Goals

1. Give AI agents useful, self-describing access to analytical data over MCP.
2. Make governance impossible to skip: no tool path reaches data without passing policy.
3. Know which AI assets (agents, models, MCP servers and tools) depend on which data, who owns them and how risky they are. See [ai-inventory.md](ai-inventory.md).
4. Stay small enough to read in one sitting: about 2,100 lines of Python including the synthetic-data generator.

## Components

```mermaid
flowchart TB
    server["server.py<br/>MCP tools, resources, CLI"] --> service["service.py<br/>GovernedDataService"]
    service --> policy["policy.py<br/>auth, grants, masking, view compilation"]
    service --> guardrails["guardrails.py<br/>static SQL validation"]
    service --> engine["engine.py<br/>DuckDB execution"]
    service --> quality["quality.py<br/>freshness, nulls, drift"]
    service --> catalog["catalog.py<br/>models + lineage graph"]
    service --> audit["audit.py<br/>hash-chained JSONL"]
    service --> metrics["metrics.py<br/>Prometheus text"]
    service --> graph["graph.py<br/>knowledge graph, impact, model lineage"]
    service --> inventory["inventory.py<br/>inventory file"]
    scan["governed-mcp-scan<br/>inventory.py main()"] --> inventory
    scan --> risk["risk.py<br/>risk tiers"]
    risk --> graph
    engine --> policy
    policy --> catalog
```

| Module | Responsibility | Depends on |
|---|---|---|
| `server.py` | Registers MCP tools (`list_datasets`, `describe_dataset`, `query_dataset`, `get_lineage`, `check_quality`, `list_ai_assets`, `get_asset`, `impact_analysis`, `model_lineage`) and resources (`catalog://datasets`, `metrics://prometheus`), plus a `/metrics` HTTP route. Converts governance exceptions to MCP tool errors. Resolves the principal at startup. | MCP SDK, `service` |
| `service.py` | Transport-independent core. Each public method takes a `Principal`, enforces policy, and runs inside `_governed()`, a context manager that writes exactly one audit record and one metrics observation per call, including on failure. | everything below |
| `policy.py` | Pydantic models for `policies.yaml`. Hashed API-key authentication. Builds the SQL view each role sees for each dataset. | `catalog` |
| `guardrails.py` | Parses SQL with sqlglot and rejects anything that is not one read-only query over allow-listed, unqualified dataset names. | sqlglot |
| `engine.py` | Opens a fresh in-memory DuckDB connection per query, attaches the warehouse read-only, creates the role's views, locks the configuration, then executes with a row cap and a timeout. | duckdb, `policy` |
| `catalog.py` | Pydantic models for `catalog.yaml`, reference validation, and upstream/downstream lineage traversal (BFS). | pydantic, PyYAML |
| `quality.py` | Freshness against SLA, null rate against threshold, schema drift against the catalog. | duckdb |
| `audit.py` | Append-only JSONL writer with a SHA-256 hash chain, plus `verify_chain`. | stdlib |
| `metrics.py` | Counters and a latency histogram, rendered in Prometheus text format. | stdlib |
| `seed.py` | Deterministic synthetic warehouse generator. | duckdb |
| `inventory.py` | Discovers assets from manifests, MCP client configs and the catalog; reconciles with the previous inventory (first/last seen, new/changed/removed); writes `data/inventory.json` atomically. The `governed-mcp-scan` CLI. | pydantic, PyYAML |
| `risk.py` | Assigns a risk tier and reasons to every asset from what it can reach in the graph. | `graph` |
| `graph.py` | Graph elements from the inventory, `NetworkXGraph` and `Neo4jGraph` backends behind one interface, and the `impact_analysis` / `model_lineage` queries. | networkx, neo4j (optional) |

## Request lifecycle

1. **Transport.** An MCP client calls a tool over stdio or streamable HTTP. The SDK validates arguments against the tool's JSON schema, which is generated from the Python type hints.
2. **Identity.** The principal was resolved once at startup from `GOVERNED_MCP_API_KEY` (see *Identity model* below).
3. **Governed call.** `GovernedDataService` opens a `_governed` block, which starts a timer and an audit event.
4. **Authorisation.**
   - Metadata tools (`describe_dataset`, `get_lineage`, `check_quality`) check `principal.can_read(dataset)`. Unknown and forbidden datasets produce the same message.
   - AI asset tools require `ai_inventory: true` on the role; `impact_analysis` and `get_asset` on a dataset also require read access to it.
   - `query_dataset` runs `validate_query` with the set of datasets the role can read.
5. **Execution** (`query_dataset` only):
   ```sql
   -- fresh in-memory connection per request
   ATTACH 'data/warehouse.duckdb' AS src (READ_ONLY);
   CREATE VIEW "companies" AS
     SELECT "company_id", "ticker", ...,
            regexp_replace(CAST("ir_contact_email" AS VARCHAR), '^(.)[^@]*(@.*)$', '\1***\2') AS "ir_contact_email",
            ...
     FROM src."companies" WHERE region = 'EMEA';
   -- ...one view per readable dataset...
   SET enable_external_access = false;
   SET lock_configuration = true;
   -- then the caller's query, with bound parameters
   ```
   A `threading.Timer` calls `connection.interrupt()` when the timeout expires. Results are fetched with `fetchmany(max_rows + 1)` so truncation can be reported without materialising the full result.
6. **Response.** Rows come back with a `governance` block (datasets, masked columns, row filters, row cap) and a `lineage` block (the upstreams of every dataset touched).
7. **Audit and metrics.** When the `_governed` block exits, normally or by exception, it records the decision (`allow` / `deny` / `error`), reason, datasets, row count and latency.

## Identity model

MCP's stdio transport has no request headers: the client launches the server as a subprocess, so the identity belongs to the process. The server reads `GOVERNED_MCP_API_KEY` at startup, hashes it, and resolves it to a principal. A bad or missing key stops the process before it serves anything.

For the HTTP transport the same model applies (one key per deployment). Per-request identity, with OAuth bearer tokens checked by the SDK's `TokenVerifier`, is the next step. `GovernedDataService` already takes the principal as an argument on every call, so only `server.py` would change.

## Data model

Five synthetic datasets. Arrows show lineage as declared in `catalog.yaml`:

```mermaid
flowchart LR
    ref[vendor.reference_data] --> companies
    filings[vendor.filings_feed] --> fundamentals
    eod[exchange.eod_prices] --> market_prices
    esgv[vendor.esg_research] --> esg_scores
    companies --> fundamentals & market_prices & esg_scores
    fundamentals --> valuation_snapshot
    market_prices --> valuation_snapshot
```

| Dataset | Grain | Rows (default seed) | Notes |
|---|---|---|---|
| `companies` | issuer | 30 | Contains PII (IR contact) and a confidential identifier (LEI) |
| `fundamentals` | issuer × fiscal quarter | 240 | ~3% NULL `total_debt`, within its 10% threshold |
| `market_prices` | issuer × trading day | 3,600 | Seeded random walk |
| `esg_scores` | issuer × month | 90 | Licensed (confidential). Seeded ~45 days stale to fail its 30-day SLA |
| `valuation_snapshot` | issuer | 30 | Derived in SQL from the two upstreams (market cap, P/E, debt/revenue) |

## Testing strategy

- Unit tests target pure functions (`validate_query`, `mask_expression`, `Catalog.lineage`, `verify_chain`).
- Service tests run real queries against a session-scoped seeded warehouse in a temp directory. Each test gets a fresh audit log and policy object, so tests can change limits without affecting each other.
- End-to-end tests drive the actual `MCPServer` through the SDK's in-process `Client`, covering argument schemas, structured output and error mapping.
- The sample manifests are scanned once per session into a temp inventory. Re-scan tests copy the manifests to a temp folder and edit them.
- Graph assertions live in one function (`check_backend`) that runs against NetworkX always and against Neo4j when `NEO4J_URI` is set.
- No mocks of DuckDB or the SDK. The whole suite runs offline in a few seconds.

## Scaling notes

- **Connection per request.** The fresh in-memory connection plus view creation costs milliseconds, and it guarantees no state leaks between principals. Under heavy load, connections could be pooled per role, since views depend only on the role.
- **Warehouse swap.** `QueryEngine` is the only DuckDB-specific execution component. On a cloud warehouse, the governed views become secure views or native masking and row access policies. The server keeps guardrails, audit, lineage and the MCP surface.
- **Multiple replicas.** The audit log would move to a shared append-only store, and metrics would be scraped per replica. The inventory would move from a JSON file to a table, and the graph to the Neo4j backend so replicas share it.
