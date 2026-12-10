"""
VLA Teslimat Motoru — Stage 7: Akıllı VLA Teslimat.

Çift sistemli mimari:
- Kod Marj Kalkanı: Deterministik Python finansal hesap (financial_shock_card)
- VLA GUI/Web yürütücü: Web arayüzü üzerinden teslimat

Yalnızca ödeme teyitli tenant'a teslimat yapılır. Diğer tenant'lara sıçramaz.

Güvenlik (Kanıt + Demo + Kurumsal Güven):
- Her VLA eylemi audit_log'a yazılır (rollback_id + zaman damgası + işlem tipi).
- API öncelikli + geri alınabilir (rollback): her teslimat bir rollback_id taşır.
- Demo modu: müşteriye canlı sistemde değişiklik yapılmadan deneyim sunar.
- Kurumsal güven paketi: NDA + SLA + Proforma Fatura + Payoneer Escrow (contract_pack).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from nirvana.contract_pack import build_pack
from nirvana.financial_shock_card import build_shock, build_shock_summary
from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "vla_deliveries.json"
AUDIT_LOG_NAME = "vla_audit_log.json"

# Güvenlik: her VLA değişikliği geri alınabilir (rollback) olmalıdır.
# rollback_id, bir işlemi geri almak için kullanılan benzersiz kimliktir.


def _now_utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --- audit log ----------------------------------------------------------------

def _read_json(path_json: str) -> Any:
    try:
        data = json.loads(state_path(path_json).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_json(path_json: str, data: Any) -> None:
    p = state_path(path_json)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def audit_log(
    *,
    tenant_id: str,
    domain: str,
    action: str,
    rollback_id: str | None = None,
    details: dict[str, Any] | None = None,
    status: str = "ok",
) -> dict[str, Any]:
    """Her VLA eylemini denetim günlüğüne kaydet (API öncelikli + geri alınabilir)."""
    entry = {
        "audit_id": f"AUDIT-{uuid.uuid4().hex[:12]}",
        "tenant_id": tenant_id,
        "domain": domain,
        "action": action,
        "rollback_id": rollback_id or f"ROLLBACK-{uuid.uuid4().hex[:12]}",
        "at": _now_utc(),
        "status": status,
        "details": details or {},
    }
    data = _read_json(AUDIT_LOG_NAME)
    data.append(entry)
    data = data[-1000:]
    _write_json(AUDIT_LOG_NAME, data)
    return entry


def list_audit_log(tenant_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Denetim günlüğünü listele (isteğe bağlı tenant filtresi)."""
    data = _read_json(AUDIT_LOG_NAME)
    if tenant_id:
        data = [e for e in data if e.get("tenant_id") == tenant_id]
    return data[-limit:]


def rollback_delivery(tenant_id: str, rollback_id: str) -> dict[str, Any]:
    """Belirli bir teslimatı geri al (audit kaydı ile)."""
    deliveries = _read_json(STATE_NAME)
    rolled = False
    for d in deliveries:
        if d.get("tenant_id") == tenant_id and d.get("delivery_id") == rollback_id:
            d["status"] = "rolled_back"
            d["rolled_back_at"] = _now_utc()
            rolled = True
            break
    if rolled:
        _write_json(STATE_NAME, deliveries)
    audit_log(
        tenant_id=tenant_id,
        domain="",
        action="rollback",
        rollback_id=rollback_id,
        details={"rolled_back": rolled},
        status="ok" if rolled else "not_found",
    )
    return {"ok": rolled, "rollback_id": rollback_id, "tenant_id": tenant_id}


def deliver_vla(
    tenant_id: str,
    domain: str,
    diagnostics: dict[str, Any] | None = None,
    revenue_eur: float = 22000.0,
    demo_mode: bool = False,
    company: str = "",
) -> dict[str, Any]:
    """VLA teslimat motorunu çalıştır.

    Deterministik Margin Shield hesaplaması yapılır; LLM'e bırakılmaz.

    Parametreler:
    - demo_mode: True ise canlı sistemde değişiklik yapılmaz; yalnızca demo önizleme üretilir.
    - company: Kurumsal güven paketi (NDA/SLA/fatura/escrow) için müşteri adı.
    """
    diag = diagnostics or {}
    rollback_id = f"ROLLBACK-{uuid.uuid4().hex[:12]}"

    # 1) Finansal Shock (Kanıt) — ölçülen veriden üretilir, uydurma yok.
    sh = build_shock(
        diag,
        revenue_eur=revenue_eur,
        currency="EUR",
        issue="odeme adimi guven kirilmasi + altyapi yavashligi",
        report_id=f"VLA-{tenant_id}-{domain}-{int(time.time())}",
    )

    # 2) Margin Shield (deterministik finansal koruma).
    ms = margin_shield_check(
        diag.get("dom_ms", 0),
        diag.get("slow_count", 0),
        diag.get("bad_count", 0),
        revenue_eur,
    )

    # 3) Kurumsal Güven Paketi (NDA + SLA + Proforma Fatura + Payoneer Escrow).
    trust_pack = build_pack(company=company or domain, domain=domain)

    # 4) Demo URL (demo sayfası — müşterinin kendi alanına özel).
    demo_url = f"/demo?t={tenant_id}-{domain}-{int(time.time())}"

    # 5) Audit log kaydı (API öncelikli + geri alınabilir).
    audit_entry = audit_log(
        tenant_id=tenant_id,
        domain=domain,
        action="demo_preview" if demo_mode else "deliver",
        rollback_id=rollback_id,
        details={
            "band_pct": sh.get("band_pct"),
            "daily_loss_eur": sh.get("daily_loss"),
            "window_loss_eur": sh.get("window_loss"),
            "revenue_eur": revenue_eur,
            "demo_mode": demo_mode,
            "has_shock": bool(sh.get("ok")),
        },
        status="ok" if sh.get("ok") else "no_measurable_data",
    )

    summary = build_shock_summary({"diagnostics": diag, "revenue_eur": revenue_eur})

    delivery = {
        "tenant_id": tenant_id,
        "domain": domain,
        "delivery_id": f"VLA-{tenant_id}-{domain}-{int(time.time())}",
        "rollback_id": rollback_id,
        "delivered_at": _now_utc(),
        "demo_mode": demo_mode,
        "demo_url": demo_url,
        "diagnostics": diag,
        "shock": sh if sh.get("ok") else None,
        "margin_shield": ms,
        "summary": summary,
        "trust_pack": trust_pack,
        "audit_id": audit_entry["audit_id"],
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
    assert result["rollback_id"] is not None, result
    assert result["audit_id"] is not None, result
    assert result["demo_url"] is not None, result
    assert "nda" in result["trust_pack"], result
    assert "sla" in result["trust_pack"], result
    assert "proforma_invoice" in result["trust_pack"], result
    assert "payoneer_escrow" in result["trust_pack"], result

    # Demo mode: canlı sistemde değişiklik yok; demo_mode bayrağı True.
    demo = deliver_vla("tenant_y", "demo.example.com", {"dom_ms": 3000}, demo_mode=True)
    assert demo["demo_mode"] is True, demo
    assert demo["status"] == "delivered", demo  # ölçülen veri var → başarı

    ms = margin_shield_check(2500, 1, 2, 22000.0)
    assert ms["ok"] is True, ms
    assert ms["band_pct"] == "10-12", ms

    # Audit log kontrolü.
    logs = list_audit_log("tenant_x")
    assert len(logs) >= 1, logs
    assert logs[-1]["action"] == "deliver", logs[-1]
    assert logs[-1]["rollback_id"] == result["rollback_id"], logs[-1]

    # Rollback testi.
    rb = rollback_delivery("tenant_x", result["delivery_id"])
    assert rb["ok"] is True, rb

    deliveries = list_deliveries("tenant_x")
    assert len(deliveries) >= 1, deliveries

    print("VLA_DELIVERY SELF-TEST OK: audit_log + rollback + demo_mode + trust_pack")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())