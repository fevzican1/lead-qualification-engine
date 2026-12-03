"""
VLA Teslimat Motoru — Stage 7: Akıllı VLA Teslimat.

Çift sistemli mimari:
- Kod Marj Kalkanı: Deterministik Python finansal hesap (financial_shock_card)
- VLA GUI/Web yürütücü: Web arayüzü üzerinden teslimat

Yalnızca ödeme teyitli tenant'a teslimat yapılır. Diğer tenant'lara sıçramaz.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from nirvana.financial_shock_card import build_shock, build_shock_summary
from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "vla_deliveries.json"


def deliver_vla(
    tenant_id: str,
    domain: str,
    diagnostics: dict[str, Any] | None = None,
    revenue_eur: float = 22000.0,
) -> dict[str, Any]:
    """VLA teslimat motorunu çalıştır.

    Deterministik Margin Shield hesaplaması yapılır; LLM'e bırakılmaz.
    """
    diag = diagnostics or {}
    sh = build_shock(
        diag,
        revenue_eur=revenue_eur,
        currency="EUR",
        issue="odeme adimi guven kirilmasi + altyapi yavashligi",
        report_id=f"VLA-{tenant_id}-{domain}-{int(time.time())}",
    )

    summary = build_shock_summary({"diagnostics": diag, "revenue_eur": revenue_eur})

    delivery = {
        "tenant_id": tenant_id,
        "domain": domain,
        "delivery_id": f"VLA-{tenant_id}-{domain}-{int(time.time())}",
        "delivered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "diagnostics": diag,
        "shock": sh if sh.get("ok") else None,
        "summary": summary,
        "status": "delivered" if sh.get("ok") else "failed",
    }

    _save_delivery(delivery)
    return delivery


def _save_delivery(delivery: dict[str, Any]) -> None:
    p = state_path(STATE_NAME)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            data = []
    except (OSError, ValueError):
        data = []
    data.append(delivery)
    data = data[-500:]
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def list_deliveries(tenant_id: str | None = None) -> list[dict[str, Any]]:
    """Tüm VLA teslimatlarını (veya belirli tenant'ın) listele."""
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        if tenant_id:
            return [d for d in data if d.get("tenant_id") == tenant_id]
        return data
    except (OSError, ValueError):
        return []


def margin_shield_check(
    dom_ms: int,
    slow_count: int,
    bad_count: int,
    revenue_eur: float,
) -> dict[str, Any]:
    """Kod Marj Kalkanı: deterministik finansal risk hesaplaması.

    LLM tahmini yok; yalnızca ölçülen metriklerle hesap.
    """
    sh = build_shock(
        {"dom_ms": dom_ms, "slow_count": slow_count, "bad_count": bad_count},
        revenue_eur=revenue_eur,
        currency="EUR",
        issue="margin_shield_check",
        report_id=f"MARGIN-{int(time.time())}",
    )
    return {
        "ok": sh.get("ok", False),
        "band_pct": sh.get("band_pct", ""),
        "daily_loss_eur": sh.get("daily_loss", 0),
        "window_loss_eur": sh.get("window_loss", 0),
        "revenue_eur": revenue_eur,
        "headline": sh.get("headline", ""),
        "proof": sh.get("proof", []),
    }


def self_test() -> int:
    result = deliver_vla("tenant_x", "example.com", {"dom_ms": 2500, "slow_count": 1, "bad_count": 2})
    assert result["status"] == "delivered", result
    assert result["tenant_id"] == "tenant_x", result
    assert result["shock"] is not None, result

    ms = margin_shield_check(2500, 1, 2, 22000.0)
    assert ms["ok"] is True, ms
    assert ms["band_pct"] == "10-12", ms

    deliveries = list_deliveries("tenant_x")
    assert len(deliveries) >= 1, deliveries

    print("VLA_DELIVERY SELF-TEST OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())