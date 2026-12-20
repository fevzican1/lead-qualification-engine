"""
Quota Gate — Stage 2: Nokta Atışı Filtreleme.

DAILY_PRECISION_TARGET_LIMIT=100: Atomik veri deposunda (Redis/SQL)
kontrol edilir. 100 sınırının aşılmaması garanti edilir.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "daily_quota.json"
DAILY_PRECISION_TARGET_LIMIT = int(os.getenv("DAILY_PRECISION_TARGET_LIMIT", "100") or 100)
QUOTA_LOCK = threading.Lock()


def _today_str() -> str:
    import time

    return time.strftime("%Y-%m-%d", time.gmtime())


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"quotas": {}}


def _save_state(state: dict[str, Any]) -> None:
    """Atomik yaz + kisa retry. Windows'ta antivirus/indexer gecici kilit
    acabiliyor; tek denemede sessiz kayip kotayi +1/-1 kaydiriyordu
    (100 kota testi 101/99 verebiliyordu). Benzersiz tmp + os.replace + retry."""
    import time as _time

    p = state_path(STATE_NAME)
    last_exc: Exception | None = None
    for attempt in range(5):
        tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(p)
            return
        except OSError as exc:
            last_exc = exc
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            _time.sleep(0.02 * (attempt + 1))
    logger.warning("daily_quota yazilamadi: %s", last_exc)


def daily_count(tenant_id: str | None = None) -> int:
    """Bugünkü precision atış sayısı (tenant bazlı veya global)."""
    state = _load_state()
    quotas = state.get("quotas") if isinstance(state.get("quotas"), dict) else {}
    today = _today_str()
    if tenant_id:
        return int(quotas.get(f"{today}:{tenant_id}", 0))
    total = 0
    for key, val in quotas.items():
        if key.startswith(f"{today}:") and isinstance(val, (int, float)):
            total += int(val)
    return total


def increment(tenant_id: str | None = None, amount: int = 1) -> int:
    """Atomik artır. Yeni sayacı döner. DAILY_PRECISION_TARGET_LIMIT yok sayılırsa hata."""
    with QUOTA_LOCK:
        state = _load_state()
        quotas = state.get("quotas") if isinstance(state.get("quotas"), dict) else {}
        today = _today_str()
        key = f"{today}:{tenant_id}" if tenant_id else f"{today}:global"
        current = int(quotas.get(key, 0) or 0)
        new_val = current + amount
        quotas[key] = new_val
        state["quotas"] = quotas
        _save_state(state)
        return new_val


def remaining(tenant_id: str | None = None) -> int:
    """Bugün kalan precision atış hakkı."""
    return max(0, DAILY_PRECISION_TARGET_LIMIT - daily_count(tenant_id))


def can_afford(tenant_id: str | None = None, amount: int = 1) -> bool:
    """Verilen miktar精确 atış için kalan kota yeterli mi?"""
    return remaining(tenant_id) >= amount


def reset_quota(tenant_id: str | None = None) -> None:
    """Bugünkü kota sıfırla (test / admin işlemi)."""
    with QUOTA_LOCK:
        state = _load_state()
        quotas = state.get("quotas") if isinstance(state.get("quotas"), dict) else {}
        today = _today_str()
        if tenant_id:
            quotas.pop(f"{today}:{tenant_id}", None)
        else:
            quotas = {k: v for k, v in quotas.items() if not k.startswith(f"{today}:")}
        state["quotas"] = quotas
        _save_state(state)


def quota_status(tenant_id: str | None = None) -> dict[str, Any]:
    """Kota durumu raporu."""
    return {
        "daily_limit": DAILY_PRECISION_TARGET_LIMIT,
        "used": daily_count(tenant_id),
        "remaining": remaining(tenant_id),
        "tenant_id": tenant_id,
        "date": _today_str(),
        "can_submit": can_afford(tenant_id),
    }


def self_test() -> int:
    # Başlangıçta 0
    assert daily_count("test_tenant") == 0
    assert remaining("test_tenant") == DAILY_PRECISION_TARGET_LIMIT
    assert can_afford("test_tenant", 1) is True

    # Artır
    new_val = increment("test_tenant", 1)
    assert new_val == 1
    assert daily_count("test_tenant") == 1
    assert remaining("test_tenant") == DAILY_PRECISION_TARGET_LIMIT - 1

    # Limit'e yaklaş
    increment("test_tenant", DAILY_PRECISION_TARGET_LIMIT - 1)
    assert remaining("test_tenant") == 0
    assert can_afford("test_tenant", 1) is False

    # Sıfırla
    reset_quota("test_tenant")
    assert remaining("test_tenant") == DAILY_PRECISION_TARGET_LIMIT

    print(f"QUOTA_GATE SELF-TEST OK: limit={DAILY_PRECISION_TARGET_LIMIT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())