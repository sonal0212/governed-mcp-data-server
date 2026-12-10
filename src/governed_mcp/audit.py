"""Append-only audit log (JSON Lines) with a hash chain for tamper evidence.

Every record carries ``prev_hash`` (the previous record's hash) and ``hash``
(SHA-256 of the record itself). Editing or deleting a past line breaks the
chain, which ``verify_chain`` detects. Records never contain row values.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

Decision = Literal["allow", "deny", "error"]
GENESIS = "0" * 64


def _digest(record: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(record, sort_keys=True, default=str).encode()).hexdigest()


class AuditLog:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last_hash = self._read_last_hash()

    def _read_last_hash(self) -> str:
        if not self.path.exists():
            return GENESIS
        last = GENESIS
        with self.path.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    last = json.loads(line)["hash"]
        return last

    def record(
        self,
        *,
        principal: str,
        role: str,
        tool: str,
        decision: Decision,
        datasets: list[str] | None = None,
        rows_returned: int = 0,
        reason: str | None = None,
        latency_ms: float | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            entry: dict[str, Any] = {
                "ts": datetime.now(UTC).isoformat(),
                "principal": principal,
                "role": role,
                "tool": tool,
                "datasets": sorted(datasets or []),
                "decision": decision,
                "rows_returned": rows_returned,
                "reason": reason,
                "latency_ms": None if latency_ms is None else round(latency_ms, 2),
                "query_sha256": hashlib.sha256(query.encode()).hexdigest() if query else None,
                "prev_hash": self._last_hash,
            }
            entry["hash"] = _digest(entry)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")
            self._last_hash = entry["hash"]
            return entry

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.path.open(encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]


def verify_chain(records: list[dict[str, Any]]) -> bool:
    prev = GENESIS
    for rec in records:
        body = {k: v for k, v in rec.items() if k != "hash"}
        if rec.get("prev_hash") != prev or _digest(body) != rec.get("hash"):
            return False
        prev = rec["hash"]
    return True
