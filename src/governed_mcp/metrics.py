"""Minimal in-process metrics rendered in the Prometheus text exposition format."""

from __future__ import annotations

import threading
from collections import defaultdict

LATENCY_BUCKETS_MS = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000)


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls: dict[tuple[str, str], int] = defaultdict(int)  # (tool, decision) -> count
        self.rows: dict[str, int] = defaultdict(int)  # tool -> rows returned
        self.latency_buckets: dict[tuple[str, float], int] = defaultdict(int)
        self.latency_sum: dict[str, float] = defaultdict(float)
        self.latency_count: dict[str, int] = defaultdict(int)

    def observe(self, tool: str, decision: str, latency_ms: float, rows: int = 0) -> None:
        with self._lock:
            self.calls[(tool, decision)] += 1
            self.rows[tool] += rows
            self.latency_sum[tool] += latency_ms
            self.latency_count[tool] += 1
            for le in (*LATENCY_BUCKETS_MS, float("inf")):
                if latency_ms <= le:
                    self.latency_buckets[(tool, le)] += 1

    def render(self) -> str:
        with self._lock:
            lines = [
                "# HELP mcp_tool_calls_total Tool calls by tool and governance decision.",
                "# TYPE mcp_tool_calls_total counter",
            ]
            for (tool, decision), n in sorted(self.calls.items()):
                lines.append(f'mcp_tool_calls_total{{tool="{tool}",decision="{decision}"}} {n}')
            lines += [
                "# HELP mcp_rows_returned_total Rows returned to callers.",
                "# TYPE mcp_rows_returned_total counter",
            ]
            for tool, n in sorted(self.rows.items()):
                lines.append(f'mcp_rows_returned_total{{tool="{tool}"}} {n}')
            lines += [
                "# HELP mcp_tool_latency_ms Tool latency in milliseconds.",
                "# TYPE mcp_tool_latency_ms histogram",
            ]
            for tool in sorted(self.latency_count):
                for le in (*LATENCY_BUCKETS_MS, float("inf")):
                    label = "+Inf" if le == float("inf") else str(le)
                    count = self.latency_buckets[(tool, le)]
                    lines.append(f'mcp_tool_latency_ms_bucket{{tool="{tool}",le="{label}"}} {count}')
                lines.append(f'mcp_tool_latency_ms_sum{{tool="{tool}"}} {self.latency_sum[tool]:.3f}')
                lines.append(f'mcp_tool_latency_ms_count{{tool="{tool}"}} {self.latency_count[tool]}')
            return "\n".join(lines) + "\n"
