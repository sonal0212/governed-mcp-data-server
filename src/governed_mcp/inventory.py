"""AI asset discovery and inventory.

A scan reads three offline sources:

- agent / model / MCP server manifests (YAML, one asset per file),
- MCP client configs (Claude Desktop ``claude_desktop_config.json`` or ``.mcp.json``),
  which reveal servers people actually run, registered or not,
- the data catalog (datasets and their upstream sources).

Each asset gets an id (``kind:name``), an owner, typed relations to other assets,
a risk tier (see ``risk.py``) and a content fingerprint. ``reconcile`` compares a
scan with the previous inventory to stamp first/last-seen times and report
new, changed and removed assets. The inventory is a JSON file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Field

from governed_mcp.catalog import Catalog, Classification

AssetKind = Literal["agent", "model", "mcp_server", "mcp_tool", "dataset", "source"]
RelType = Literal["USES", "EXPOSES", "READS", "TRAINED_ON", "DERIVED_FROM", "OWNED_BY"]
RiskTier = Literal["low", "medium", "high"]


class Relation(BaseModel):
    type: RelType
    target: str


class Asset(BaseModel):
    id: str
    kind: AssetKind
    name: str
    owner: str | None = None
    description: str = ""
    discovered_in: list[str] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)
    relations: list[Relation] = Field(default_factory=list)
    risk_tier: RiskTier = "low"
    risk_reasons: list[str] = Field(default_factory=list)
    fingerprint: str = ""
    status: Literal["active", "removed"] = "active"
    first_seen: str | None = None
    last_seen: str | None = None

    def compute_fingerprint(self) -> str:
        """Hash of what the asset *is*; excludes derived risk and timestamps."""
        body = self.model_dump(include={"kind", "name", "owner", "description", "attributes", "relations"})
        return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]


# -- manifest schemas (validated, so a bad manifest fails the scan loudly) -----


class _Manifest(BaseModel, extra="forbid"):
    name: str
    owner: str
    description: str = ""


class AgentManifest(_Manifest):
    kind: Literal["agent"]
    models: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list, description="'server/tool' references")


class ModelManifest(_Manifest):
    kind: Literal["model"]
    provider: str
    hosting: Literal["internal", "external"]
    artifact_uri: str | None = None
    trained_on: list[str] = Field(default_factory=list, description="dataset names")
    derived_from: list[str] = Field(default_factory=list, description="base model names")


class ToolManifest(BaseModel, extra="forbid"):
    name: str
    read_only: bool
    reads: list[str] = Field(default_factory=list)


class ServerManifest(_Manifest):
    kind: Literal["mcp_server"]
    policy_enforced: bool = False
    tools: list[ToolManifest] = Field(default_factory=list)


class _AnyManifest(BaseModel):
    doc: Annotated[AgentManifest | ModelManifest | ServerManifest, Field(discriminator="kind")]


# -- discovery ------------------------------------------------------------------


def _rel(type_: RelType, target: str) -> Relation:
    return Relation(type=type_, target=target)


def _owned(owner: str | None) -> list[Relation]:
    return [_rel("OWNED_BY", f"owner:{owner}")] if owner else []


def discover_manifests(folder: Path) -> list[Asset]:
    assets: list[Asset] = []
    for path in sorted(folder.glob("*.y*ml")):
        try:
            m = _AnyManifest(doc=yaml.safe_load(path.read_text(encoding="utf-8"))).doc
        except Exception as exc:
            raise ValueError(f"invalid manifest {path}: {exc}") from exc
        where = [path.as_posix()]
        common = {"name": m.name, "owner": m.owner, "description": m.description, "discovered_in": where}
        if isinstance(m, AgentManifest):
            rels = [_rel("USES", f"model:{x}") for x in m.models] + [_rel("USES", f"mcp_tool:{t}") for t in m.tools]
            assets.append(Asset(id=f"agent:{m.name}", kind="agent", relations=rels + _owned(m.owner), **common))
        elif isinstance(m, ModelManifest):
            rels = [_rel("TRAINED_ON", f"dataset:{d}") for d in m.trained_on]
            rels += [_rel("DERIVED_FROM", f"model:{b}") for b in m.derived_from]
            attrs = {"provider": m.provider, "hosting": m.hosting, "artifact_uri": m.artifact_uri}
            assets.append(
                Asset(id=f"model:{m.name}", kind="model", attributes=attrs, relations=rels + _owned(m.owner), **common)
            )
        else:
            server_id = f"mcp_server:{m.name}"
            rels = []
            for tool in m.tools:
                tool_id = f"mcp_tool:{m.name}/{tool.name}"
                rels.append(_rel("EXPOSES", tool_id))
                assets.append(
                    Asset(
                        id=tool_id,
                        kind="mcp_tool",
                        name=f"{m.name}/{tool.name}",
                        owner=m.owner,
                        discovered_in=where,
                        attributes={"read_only": tool.read_only, "policy_enforced": m.policy_enforced},
                        relations=[_rel("READS", f"dataset:{d}") for d in tool.reads] + _owned(m.owner),
                    )
                )
            attrs = {"registered": True, "policy_enforced": m.policy_enforced}
            assets.append(
                Asset(id=server_id, kind="mcp_server", attributes=attrs, relations=rels + _owned(m.owner), **common)
            )
    return assets


def discover_mcp_configs(paths: list[Path]) -> list[Asset]:
    """MCP servers configured in client config files.

    Only the launch command / URL and the *names* of environment variables are
    recorded. Env values and args beyond the package name are dropped: they
    often hold tokens or local paths.
    """
    assets: list[Asset] = []
    for path in paths:
        servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
        for name, cfg in servers.items():
            launch = cfg.get("url") or " ".join([cfg.get("command", "?"), *cfg.get("args", [])[:2]])
            assets.append(
                Asset(
                    id=f"mcp_server:{name}",
                    kind="mcp_server",
                    name=name,
                    discovered_in=[path.as_posix()],
                    attributes={"registered": False, "launch": launch, "env_keys": sorted(cfg.get("env", {}))},
                )
            )
    return assets


def discover_catalog(catalog: Catalog, catalog_path: str) -> list[Asset]:
    assets = [
        Asset(id=f"source:{name}", kind="source", name=name, description=src.description, discovered_in=[catalog_path])
        for name, src in catalog.sources.items()
    ]
    for ds in catalog.datasets.values():
        cols = ds.columns
        rels = [_rel("DERIVED_FROM", f"dataset:{u}" if u in catalog.datasets else f"source:{u}") for u in ds.upstreams]
        assets.append(
            Asset(
                id=f"dataset:{ds.name}",
                kind="dataset",
                name=ds.name,
                owner=ds.owner,
                description=ds.description,
                discovered_in=[catalog_path],
                attributes={
                    "classification": ds.classification.value,
                    "pii_columns": [c for c, col in cols.items() if col.classification == Classification.PII],
                    "confidential_columns": [
                        c for c, col in cols.items() if col.classification == Classification.CONFIDENTIAL
                    ],
                },
                relations=rels + _owned(ds.owner),
            )
        )
    return assets


def merge(assets: list[Asset]) -> dict[str, Asset]:
    """Combine discoveries. A server found in a config *and* a manifest is one asset."""
    merged: dict[str, Asset] = {}
    for asset in assets:
        prev = merged.get(asset.id)
        if prev is None:
            merged[asset.id] = asset
        elif asset.kind == "mcp_server" and not (prev.attributes["registered"] and asset.attributes["registered"]):
            registered, config = (prev, asset) if prev.attributes["registered"] else (asset, prev)
            for key in ("launch", "env_keys"):
                if key in config.attributes:
                    registered.attributes.setdefault(key, config.attributes[key])
            registered.discovered_in = sorted({*registered.discovered_in, *config.discovered_in})
            merged[asset.id] = registered
        else:
            raise ValueError(f"duplicate asset id '{asset.id}' in {prev.discovered_in} and {asset.discovered_in}")
    return merged


# -- inventory file + reconciliation -------------------------------------------


def load_inventory(path: str | Path) -> dict[str, Any] | None:
    path = Path(path)
    if not path.exists():
        return None
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["assets"] = {a["id"]: Asset.model_validate(a) for a in doc["assets"]}
    return doc


def save_inventory(path: str | Path, doc: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = {**doc, "assets": [a.model_dump() for a in sorted(doc["assets"].values(), key=lambda a: a.id)]}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # atomic, so a reader never sees half a file


def reconcile(previous: dict[str, Asset], current: dict[str, Asset], now: str) -> dict[str, list[str]]:
    """Stamp timestamps on ``current`` and carry removed assets over as tombstones."""
    changes: dict[str, list[str]] = {"new": [], "changed": [], "removed": []}
    for asset_id, asset in current.items():
        asset.fingerprint = asset.compute_fingerprint()
        asset.last_seen = now
        prev = previous.get(asset_id)
        if prev is None or prev.status == "removed":
            asset.first_seen = now
            changes["new"].append(asset_id)
        else:
            asset.first_seen = prev.first_seen
            if prev.fingerprint != asset.fingerprint:
                changes["changed"].append(asset_id)
    for asset_id, prev in previous.items():
        if asset_id not in current:
            if prev.status == "active":
                prev.status = "removed"
                changes["removed"].append(asset_id)
            current[asset_id] = prev
    return {k: sorted(v) for k, v in changes.items()}


def scan(
    manifests: Path, mcp_configs: list[Path], catalog_path: Path, inventory_path: Path, now: datetime | None = None
) -> dict[str, Any]:
    from governed_mcp.risk import classify  # local import: risk depends on this module's models

    discovered = (
        discover_manifests(manifests)
        + discover_mcp_configs(mcp_configs)
        + discover_catalog(Catalog.load(catalog_path), catalog_path.as_posix())
    )
    current = merge(discovered)
    warnings = sorted(
        f"{a.id} {r.type} unknown asset {r.target}"
        for a in current.values()
        for r in a.relations
        if r.type != "OWNED_BY" and r.target not in current
    )
    classify(current)
    previous = load_inventory(inventory_path)
    stamp = (now or datetime.now(UTC)).isoformat()
    changes = reconcile(previous["assets"] if previous else {}, current, stamp)
    doc = {"scanned_at": stamp, "changes": changes, "warnings": warnings, "assets": current}
    save_inventory(inventory_path, doc)
    return doc


def main() -> None:
    parser = argparse.ArgumentParser(description="Discover AI assets and update the inventory")
    parser.add_argument("--manifests", type=Path, default=Path("inventory/manifests"))
    parser.add_argument(
        "--mcp-configs",
        type=Path,
        nargs="+",
        default=[Path("inventory/mcp_configs")],
        help="MCP client config files, or folders searched for *.json",
    )
    parser.add_argument("--catalog", type=Path, default=Path("catalog/catalog.yaml"))
    parser.add_argument("--out", type=Path, default=Path("data/inventory.json"))
    parser.add_argument("--neo4j", action="store_true", help="also sync the graph to Neo4j (NEO4J_URI etc.)")
    args = parser.parse_args()

    configs = sorted(f for p in args.mcp_configs for f in (p.rglob("*.json") if p.is_dir() else [p]))
    doc = scan(args.manifests, configs, args.catalog, args.out)
    active = [a for a in doc["assets"].values() if a.status == "active"]
    for kind in ("agent", "model", "mcp_server", "mcp_tool", "dataset", "source"):
        of_kind = [a for a in active if a.kind == kind]
        tiers = {t: sum(a.risk_tier == t for a in of_kind) for t in ("high", "medium", "low")}
        print(f"{kind:<11} {len(of_kind):>3}   high={tiers['high']} medium={tiers['medium']} low={tiers['low']}")
    for change, ids in doc["changes"].items():
        print(f"{change:<8} {len(ids):>3}  {', '.join(ids[:6])}{' ...' if len(ids) > 6 else ''}")
    for warning in doc["warnings"]:
        print(f"warning: {warning}")
    print(f"wrote {args.out}")
    if args.neo4j:
        from governed_mcp.graph import Neo4jGraph, graph_elements

        graph = Neo4jGraph.from_env()
        graph.load(*graph_elements(doc["assets"].values()))
        graph.close()
        print(f"synced graph to {os.environ.get('NEO4J_URI')}")


if __name__ == "__main__":
    main()
