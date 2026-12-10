# AI asset inventory and knowledge graph

## Asset model

Every asset has an id of the form `kind:name`:

| Kind | Example id | Discovered from |
|---|---|---|
| `agent` | `agent:research-assistant` | manifest |
| `model` | `model:esg-risk-classifier` | manifest |
| `mcp_server` | `mcp_server:governed-data` | manifest and/or MCP client config |
| `mcp_tool` | `mcp_tool:governed-data/query_dataset` | the server's manifest |
| `dataset` | `dataset:companies` | `catalog/catalog.yaml` |
| `source` | `source:vendor.esg_research` | `catalog/catalog.yaml` |

Owners are graph nodes (`owner:esg-research@example.com`), not inventory entries.

An inventory record from `data/inventory.json` (abridged):

```json
{
  "id": "model:esg-risk-classifier",
  "kind": "model",
  "owner": "esg-research@example.com",
  "discovered_in": ["inventory/manifests/esg-risk-classifier.model.yaml"],
  "attributes": {"provider": "in-house", "hosting": "internal", "artifact_uri": "s3://example-model-registry/esg-risk-classifier/3/"},
  "relations": [
    {"type": "TRAINED_ON", "target": "dataset:esg_scores"},
    {"type": "TRAINED_ON", "target": "dataset:companies"},
    {"type": "DERIVED_FROM", "target": "model:news-embedder"},
    {"type": "OWNED_BY", "target": "owner:esg-research@example.com"}
  ],
  "risk_tier": "high",
  "risk_reasons": ["PII, unmasked: dataset:companies, dataset:esg_scores", "..."],
  "fingerprint": "055bd39b12d0854c",
  "status": "active",
  "first_seen": "2026-12-10T17:30:27+00:00",
  "last_seen": "2026-12-10T17:30:27+00:00"
}
```

## Manifests

One YAML file per agent, model or MCP server in `inventory/manifests/`. Unknown fields are rejected, so typos fail the scan.

```yaml
kind: agent
name: esg-screening-agent
owner: esg-research@example.com
models: [esg-risk-classifier]
tools: [governed-data/query_dataset]        # server/tool
```

```yaml
kind: model
name: esg-risk-classifier
owner: esg-research@example.com
provider: in-house
hosting: internal                          # internal | external
artifact_uri: s3://example-model-registry/esg-risk-classifier/3/
trained_on: [esg_scores, companies]        # catalog dataset names
derived_from: [news-embedder]              # base models
```

```yaml
kind: mcp_server
name: cms-publisher
owner: comms-platform@example.com
policy_enforced: false                     # true if the server masks/filters data by role
tools:
  - {name: list_reports, read_only: true}
  - {name: publish_report, read_only: false}
  - {name: some_reader, read_only: true, reads: [companies]}
```

## MCP client configs

Any JSON file with an `mcpServers` object (desktop client config, `.mcp.json` in a repo, IDE configs using the same shape). For each entry the scanner keeps:

- the server name,
- `launch`: the `url`, or the command plus its first two arguments,
- `env_keys`: names of environment variables, never their values.

If a manifest exists for the same server name, the config entry is merged into it (`discovered_in` lists both). If not, the server is recorded with `registered: false` and no owner.

## Risk rules

Computed in `risk.py` at scan time. For each asset, the scanner walks its dependencies (`USES`, `EXPOSES`, `READS`, `TRAINED_ON`, model `DERIVED_FROM`) and stops at datasets. Data reached through a tool of a `policy_enforced` server counts as masked; if any unmasked path exists, the unmasked result wins.

| Finding | Tier |
|---|---|
| Reaches a dataset with PII columns, unmasked | high |
| Reaches a tool with `read_only: false` | high |
| Reaches PII only through policy masking | medium |
| Reaches a dataset with confidential columns, unmasked | medium |
| Reaches a model with `hosting: external` | medium |
| Depends on an asset that is not registered (no manifest, not in the catalog) | medium |
| Found only in an MCP client config, or has no owner | medium |

The tier is the highest finding; every finding is kept as a reason.

## Change detection

`fingerprint` hashes kind, name, owner, description, attributes and relations; timestamps and derived risk are excluded. On each scan:

- id not in the previous inventory (or previously removed): `new`, `first_seen = now`;
- fingerprint differs: `changed`;
- id in the previous inventory but not found now: `removed`; the record is kept with its old `last_seen`;
- every asset found gets `last_seen = now`.

## Graph queries

| Query | Traversal | Answers |
|---|---|---|
| `impact_analysis(dataset)` | reverse over `USES`, `EXPOSES`, `READS`, `TRAINED_ON`, `DERIVED_FROM` | what breaks, who to notify |
| `model_lineage(model)` | forward over `TRAINED_ON`, `DERIVED_FROM` | what the model learned from, back to sources |

Backends implement `load`, `node`, `dependents`, `dependencies`, `edges_among`. In Neo4j every node has the `:AIAsset` label (unique `id` constraint) and a kind label (`:Agent`, `:Model`, `:MCPServer`, `:MCPTool`, `:Dataset`, `:Source`, `:Owner`). `load` upserts nodes with `MERGE`, deletes nodes that left the inventory and re-syncs edges in one transaction. Labels and relationship types interpolated into Cypher come from fixed allow-lists; values are always parameters.
