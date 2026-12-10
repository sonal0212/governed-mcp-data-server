# Governance model

This document covers the controls the server enforces, where they are configured, and how they map to common data-governance requirements.

## Principles

- **Deny by default.** A role sees only the datasets it is explicitly granted. Anything not granted is invisible.
- **Policy as data.** Grants, masks, filters and limits are declared in reviewable YAML, not scattered through code.
- **One enforcement point.** Policy is compiled into the SQL views that every query runs against. No code path reads base tables on behalf of a caller.
- **Defence in depth.** Static SQL validation happens before execution, and the runtime sandbox applies during execution.
- **Everything is audited.** Allowed calls, denied calls and failed calls all produce an audit record.

## Classification

Every column in `catalog/catalog.yaml` carries a classification:

| Classification | Meaning | Default treatment |
|---|---|---|
| `public` | Safe to share broadly (tickers, dates, sectors) | Never masked |
| `internal` | Business data for internal use (prices, financials) | Never masked. Access is controlled at the dataset level |
| `confidential` | Licensed or commercially sensitive (LEI, vendor ESG scores) | Masked with `hash` unless the role unmasks `confidential` |
| `pii` | Personal data (names, emails, phones) | Masked with `redact` unless the role unmasks `pii` |

Datasets also carry a dataset-level classification, an **owner** (an accountable team mailbox) and a **freshness SLA**.

### Masking strategies

| Strategy | Output | Use when |
|---|---|---|
| `email` | `jane.doe@acme.com` → `j***@acme.com` | The domain is useful (for example, which firm) but the person is not |
| `phone` | `+1 555 0142 7781` → `***-7781` | Last digits are enough to disambiguate |
| `hash` | `5493001KJTIIGC8Y1R12` → `h_3cf9c13f3bdf` | The value must stay joinable and groupable but unreadable (pseudonymisation) |
| `redact` | anything → `[REDACTED]` | The value has no analytical use for the caller |

NULLs stay NULL under every strategy, so null-rate analysis still works on masked data. Masking runs inside the view, so predicates compare against the masked value: `WHERE ir_contact_email = 'jane.doe@acme.com'` matches nothing for a masked role. A test covers this.

`hash` is an unsalted MD5 prefix. It is a pseudonym for joins, not a cryptographic protection. Low-entropy values could be brute-forced, so a production deployment would use a keyed HMAC with a secret from a vault.

## Roles and grants

`config/policies.yaml`:

```yaml
roles:
  emea_analyst:
    datasets:
      companies:
        row_filter: "region = 'EMEA'"
        deny_columns: [ir_contact_email, ir_contact_phone]
      market_prices:
        row_filter: "company_id IN (SELECT company_id FROM src.companies WHERE region = 'EMEA')"
  esg_researcher:
    unmask: [confidential]
    datasets:
      companies: {}
      esg_scores: {}
  data_steward:
    unmask: [confidential, pii]
    datasets: "*"
```

| Control | Effect |
|---|---|
| `datasets` | Grants. `"*"` grants every catalog dataset |
| `deny_columns` | The column is dropped from the view, `describe_dataset` and the catalog resource (`hidden_columns` reports how many were hidden) |
| `unmask` | Classifications this role sees in clear |
| `row_filter` | SQL predicate appended to the view. It may use subqueries against `src.<table>` (the raw tables), which the caller can never reference directly |

Row filters are written by policy authors, not callers, so they are trusted SQL. Caller SQL is never concatenated into them.

### Role matrix (demo policy)

| | companies | fundamentals | market_prices | esg_scores | valuation_snapshot | PII | Confidential |
|---|---|---|---|---|---|---|---|
| analyst | ✓ | ✓ | ✓ | – | ✓ | masked | masked |
| emea_analyst | EMEA rows | EMEA rows | EMEA rows | – | – | removed | masked |
| esg_researcher | ✓ | – | – | ✓ | – | masked | clear |
| data_steward | ✓ | ✓ | ✓ | ✓ | ✓ | clear | clear |

`analyst` and `data_steward` also have `ai_inventory: true` (access to the AI asset tools).

## Authentication

API keys are never stored. `policies.yaml` holds `sha256(key)`, and comparison uses `hmac.compare_digest`. To add a caller:

```bash
python -c "import hashlib,secrets; k=secrets.token_urlsafe(24); print(k, hashlib.sha256(k.encode()).hexdigest())"
```

Give the key to the caller and commit only the hash.

## Query guardrails

Static checks (`guardrails.py`, on the sqlglot AST):

| Rule | Blocks |
|---|---|
| Exactly one statement | Stacked-query injection (`...; DROP TABLE x`) |
| Root must be a query (`SELECT`, set operation, CTE) | `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `CREATE`, `DROP`, `ALTER`, `COPY`, `ATTACH`, `PRAGMA`, `SET`, `INSTALL`, `CALL` |
| No forbidden nodes anywhere in the tree | DML hidden in subqueries, `SELECT ... INTO` |
| Tables must be plain identifiers | `read_csv(...)`, `read_parquet(...)`, other table functions |
| Tables must be unqualified | `src.esg_scores`, `information_schema.tables`, `main.*` |
| Tables must be allow-listed for the role | Access to datasets that were not granted |
| Length limit (`max_sql_length`) | Pathological inputs |

Runtime controls (`engine.py`):

| Control | Purpose |
|---|---|
| `ATTACH ... (READ_ONLY)` | The database file cannot be modified even if a write got through |
| `enable_external_access = false` | No filesystem, HTTP or extension loading |
| `lock_configuration = true` | The query cannot turn the settings above back on |
| Bound parameters (`?`) | Values never get interpolated into SQL |
| `max_rows` (policy cap; callers can only lower it) | Limits bulk extraction and LLM context bloat. `truncated: true` is reported |
| `timeout_seconds` (`connection.interrupt()`) | Stops runaway joins from holding resources |

## Audit

`logs/audit.jsonl` gets one JSON object per tool call:

| Field | Description |
|---|---|
| `ts` | UTC timestamp |
| `principal`, `role` | Who |
| `tool` | Which MCP tool or resource |
| `datasets` | Datasets touched, or attempted (for denials) |
| `decision` | `allow`, `deny` (policy or guardrail) or `error` (valid request, execution failed) |
| `reason` | Denial or error message |
| `rows_returned` | Rows returned to the agent |
| `latency_ms` | End-to-end latency |
| `query_sha256` | Hash of the submitted SQL (the text and parameters are not stored, since they can hold sensitive literals) |
| `prev_hash`, `hash` | Hash chain: `hash = sha256(record without hash)`, and `prev_hash` links to the previous record |

`audit.verify_chain(records)` detects edited, reordered or deleted records. Records never contain row values, and a test asserts that. The writer only opens the file in append mode and continues the existing chain on restart.

The chain gives tamper evidence, not tamper resistance: someone with write access could rewrite the whole file. For regulatory retention, ship records to WORM storage and periodically anchor the latest hash somewhere independent.

## Lineage

Each dataset declares `upstreams`, which are other datasets or external `sources`. The catalog loader rejects unknown references at startup. Lineage is exposed in three places:

- `describe_dataset`: direct upstreams and downstreams.
- `get_lineage`: the full transitive graph in either direction, with each dataset node marked `accessible` for the caller. The agent learns a dependency exists without gaining access to it.
- `query_dataset`: every result carries the upstreams of the datasets it read and the catalog version, so an answer can be traced to its sources.

Downstream traversal lists every *dataset* affected by a reference-data incident: `get_lineage("companies", "downstream")`. For the full picture, including models, tools and agents, use `impact_analysis` (see [ai-inventory.md](ai-inventory.md)).

## AI asset inventory controls

| Control | Where |
|---|---|
| `ai_inventory: true` required on the role for `list_ai_assets`, `get_asset`, `impact_analysis`, `model_lineage` | `policies.yaml`, `service._registry` |
| `impact_analysis` and `get_asset` on a dataset require read access to that dataset (same "does not exist or may not read" message) | `service._readable` |
| Dataset entries in inventory and graph results carry `accessible` for the caller | `service._mark_access` |
| Secrets in MCP client configs are never stored: only the launch command (first two args) and env var *names* | `inventory.discover_mcp_configs` |
| Every inventory tool call is audited; `model_lineage` records the training datasets it revealed | `service._governed` |
| Risk tiers and reasons are computed at scan time from reachability (see [ai-inventory.md](ai-inventory.md)) | `risk.py` |

## Data quality

`check_quality(dataset)` runs three checks against base tables. It returns only aggregates, never row values.

| Check | Pass condition | Config |
|---|---|---|
| Freshness | `now - max(freshness.column) <= sla_hours` | `freshness: {column, sla_hours}` |
| Null rates | Null rate of each column `<= max_null_rate` (default 0) | `max_null_rate` per column |
| Schema drift | Physical columns and types match the catalog exactly | `columns.*.type` |

Agents can call this before relying on a dataset. The seeded `esg_scores` fails freshness on purpose to show what that looks like.

## Mapping to common requirements

| Requirement | Mechanism |
|---|---|
| Least privilege / need-to-know | Dataset grants, `deny_columns`, row filters |
| Data minimisation (GDPR Art. 5(1)(c)) | Masking by classification, row caps, column removal |
| Pseudonymisation | `hash` mask strategy |
| Licensed-data redistribution limits | Dataset grants (`esg_scores` only for `esg_researcher`) |
| Accountability and audit trail | Hash-chained audit of every call, including denials |
| Data lineage and provenance (e.g. BCBS 239 principles) | Catalog lineage, lineage on every query result |
| Data quality monitoring | Freshness, completeness and schema conformance checks |
| Operational monitoring | Prometheus metrics by tool and decision, latency histogram |
| Inventory of AI systems (e.g. EU AI Act, NIST AI RMF "Map") | `governed-mcp-scan`: agents, models, MCP servers/tools with owners and last-seen times |
| Shadow AI detection | MCP servers found in client configs without a manifest are flagged `registered: false` |
| Training-data provenance | `model_lineage`: training datasets, root sources, PII/confidential/uncatalogued data flagged |
| Change impact assessment | `impact_analysis`: dependent datasets, models, tools, agents and owners to notify |
