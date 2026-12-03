"""
Prometheus Histogram telemetrisi (Summary yerine Histogram).

Histogram metrikleri gözlem değerlerini kovalarda (buckets) toplar,
farklı örneklerden kümelenebilir ve esnek quantile hesaplamasına izin verir.
prometheus-async ile olay döngüsü engellenmez.

Durum: nirvana/state/prometheus_histogram.json
"""

from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import Any

import config
from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "prometheus_histogram.json"
SLA_SECONDS = 0.5  # 500 ms SLA eşiği

# HTTP istek süresi kovaları (saniye): 50ms, 100ms, 250ms, 500ms, 1s, 2.5s, 5s, 10s
DEFAULT_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, float("inf"))


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"buckets": {str(b): 0 for b in DEFAULT_BUCKETS}, "count": 0, "sum": 0.0, "last_p99": None}


def _save_state(state: dict[str, Any]) -> None:
    try:
        p = state_path(STATE_NAME)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def observe(duration_seconds: float) -> None:
    """Bir HTTP isteğinin süresini histogram'a kaydeder (non-blocking)."""
    state = _load_state()
    buckets = state.setdefault("buckets", {})
    for b in DEFAULT_BUCKETS:
        key = str(b)
        if key not in buckets:
            buckets[key] = 0
        if duration_seconds <= b:
            buckets[key] = int(buckets.get(key, 0)) + 1
            break  # her gözlem tek kova (en küçük üst sınır)
    state["count"] = int(state.get("count", 0)) + 1
    state["sum"] = float(state.get("sum", 0.0)) + duration_seconds
    state["last_observed"] = time.time()
    _save_state(state)


def _quantile(state: dict[str, Any], q: float) -> float | None:
    count = int(state.get("count", 0))
    if count == 0:
        return None
    buckets = state.get("buckets", {})
    target = q * count
    cumulative = 0
    prev_le = 0.0
    for b in sorted(DEFAULT_BUCKETS, key=lambda x: (x == float("inf"), x)):
        key = str(b)
        cumulative += int(buckets.get(key, 0))
        if cumulative >= target:
            if b == float("inf"):
                return prev_le
            return float(b)
        prev_le = float(b)
    return prev_le


def p95_last() -> float | None:
    return _quantile(_load_state(), 0.95)


def p99_last() -> float | None:
    return _quantile(_load_state(), 0.99)


def sla_breached() -> bool:
    p99 = p99_last()
    return p99 is not None and p99 > SLA_SECONDS


def reset() -> None:
    _save_state({"buckets": {str(b): 0 for b in DEFAULT_BUCKETS}, "count": 0, "sum": 0.0, "last_p99": None})


def self_test() -> int:
    reset()
    for d in (0.02, 0.08, 0.15, 0.3, 0.45, 0.6, 1.2, 3.0, 8.0):
        observe(d)
    p99 = p99_last()
    p95 = p95_last()
    assert p99 is not None and p95 is not None, (p99, p95)
    assert sla_breached() is True, "P99 > 500ms olduğunda SLA ihlali olmalı"
    print(f"PROMETHEUS_HISTOGRAM SELF-TEST OK: P95={p95*1000:.0f}ms P99={p99*1000:.0f}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())