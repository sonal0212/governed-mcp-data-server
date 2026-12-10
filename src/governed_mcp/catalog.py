"""Data catalog: dataset metadata, classifications and lineage, loaded from YAML."""

from __future__ import annotations

from collections import deque
from enum import StrEnum
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator


class Classification(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    PII = "pii"


MaskStrategy = Literal["email", "phone", "hash", "redact"]

DEFAULT_MASK: dict[Classification, MaskStrategy] = {
    Classification.CONFIDENTIAL: "hash",
    Classification.PII: "redact",
}


class Column(BaseModel):
    type: str
    classification: Classification
    description: str = ""
    mask: MaskStrategy | None = None
    max_null_rate: float = 0.0

    @property
    def is_sensitive(self) -> bool:
        return self.classification in DEFAULT_MASK

    @property
    def mask_strategy(self) -> MaskStrategy | None:
        if not self.is_sensitive:
            return None
        return self.mask or DEFAULT_MASK[self.classification]


class Freshness(BaseModel):
    column: str
    sla_hours: float


class Dataset(BaseModel):
    name: str = ""
    description: str
    owner: str
    classification: Classification
    upstreams: list[str] = Field(default_factory=list)
    freshness: Freshness | None = None
    columns: dict[str, Column]


class Source(BaseModel):
    description: str = ""


class Catalog(BaseModel):
    version: str
    sources: dict[str, Source] = Field(default_factory=dict)
    datasets: dict[str, Dataset]

    @model_validator(mode="after")
    def _check_references(self) -> Catalog:
        for name, ds in self.datasets.items():
            ds.name = name
            for up in ds.upstreams:
                if up not in self.datasets and up not in self.sources:
                    raise ValueError(f"dataset '{name}' has unknown upstream '{up}'")
            if ds.freshness and ds.freshness.column not in ds.columns:
                raise ValueError(f"dataset '{name}' freshness column is not in its schema")
        return self

    @classmethod
    def load(cls, path: str | Path) -> Catalog:
        return cls.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    def get(self, name: str) -> Dataset:
        try:
            return self.datasets[name]
        except KeyError:
            raise KeyError(f"unknown dataset '{name}'") from None

    def downstreams(self, name: str) -> list[str]:
        return sorted(d.name for d in self.datasets.values() if name in d.upstreams)

    def lineage(self, name: str, direction: Literal["upstream", "downstream", "both"] = "both") -> dict:
        """Return the lineage graph around ``name`` as nodes and edges (edge = from -> to)."""
        if name not in self.datasets:
            raise KeyError(f"unknown dataset '{name}'")
        edges: set[tuple[str, str]] = set()
        seen = {name}

        def walk(step) -> None:
            queue = deque([name])
            while queue:
                node = queue.popleft()
                for nxt, edge in step(node):
                    edges.add(edge)
                    if nxt not in seen:
                        seen.add(nxt)
                        queue.append(nxt)

        def up(node: str):
            ds = self.datasets.get(node)
            return [(u, (u, node)) for u in ds.upstreams] if ds else []

        def down(node: str):
            return [(d, (node, d)) for d in self.downstreams(node)]

        if direction in ("upstream", "both"):
            walk(up)
        if direction in ("downstream", "both"):
            walk(down)

        nodes = [{"id": n, "kind": "dataset" if n in self.datasets else "source"} for n in sorted(seen)]
        return {
            "dataset": name,
            "direction": direction,
            "nodes": nodes,
            "edges": [{"from": a, "to": b} for a, b in sorted(edges)],
        }
