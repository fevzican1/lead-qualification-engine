"""
Abonelik Yaşam Döngüsü — Stage 8: Abonelik & Müşteri Hafızası.

Aktif → Pasif (PASSIVE) → Yenileme akışı.
- Pasif modda durum korunur (checkpoint)
- Yeni 5.000 EUR ödeme teyidiyle aynı checkpoint'ten devam edilir
- Müşteri hafızası: önceki raporlar, sorunlar, ödeme durumu
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "subscriptions.json"
SUBSCRIPTION_DAYS = 30
RENEWAL_AMOUNT_EUR = 5000

# Üyelik süresi dolmadan önce uyarı pencereleri (saniye)
EXPIRY_WARNING_7D = 7 * 24 * 3600   # -7 gün
EXPIRY_WARNING_3D = 3 * 24 * 3600   # -3 gün
EXPIRY_WARNING_1D = 24 * 3600       # -24 saat


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"subscriptions": {}}


def _save_state(state: dict[str, Any]) -> None:
    try:
        p = state_path(STATE_NAME)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def create_subscription(
    tenant_id: str,
    amount_eur: float = RENEWAL_AMOUNT_EUR,
    currency: str = "EUR",
    days: int = SUBSCRIPTION_DAYS,
) -> dict[str, Any]:
    """Yeni abonelik oluştur (active mod)."""
    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}

    now = time.time()
    expires_at = now + days * 24 * 3600

    sub = {
        "tenant_id": tenant_id,
        "amount_eur": amount_eur,
        "currency": currency,
        "mode": "active",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at)),
        "renewal_count": 0,
        "payment_confirmed": False,
        "customer_memory": {},
        "delivery_history": [],
    }
    subs[tenant_id] = sub
    state["subscriptions"] = subs
    _save_state(state)
    return sub


def get_subscription(tenant_id: str) -> dict[str, Any] | None:
    """Tenant'ın abonelik durumunu döndür."""
    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}
    return subs.get(tenant_id)


def confirm_payment(tenant_id: str) -> dict[str, Any]:
    """Ödeme teyidi ile aboneliği aktif et."""
    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}
    sub = subs.get(tenant_id)
    if not sub:
        return {"ok": False, "reason": "subscription_not_found", "tenant_id": tenant_id}

    sub["payment_confirmed"] = True
    sub["mode"] = "active"
    sub["confirmed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    subs[tenant_id] = sub
    state["subscriptions"] = subs
    _save_state(state)
    return {"ok": True, "tenant_id": tenant_id, "mode": "active"}


def check_expiry_warnings(tenant_id: str) -> dict[str, Any]:
    """
    Abonelik süresi dolmadan önce uyarı pencerelerini hesaplar.
    Döndürür: {"warnings": [{"days": 7, "send": True/False}, ...], "expires_at": ..., "days_left": ...}
    """
    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}
    sub = subs.get(tenant_id)
    if not sub:
        return {"ok": False, "reason": "subscription_not_found", "tenant_id": tenant_id}

    now = time.time()
    exp_str = sub.get("expires_at", "")
    exp_ts = 0.0
    if exp_str:
        try:
            exp_ts = time.mktime(time.strptime(exp_str, "%Y-%m-%dT%H:%M:%SZ"))
        except ValueError:
            exp_ts = 0.0

    if exp_ts <= 0:
        return {"ok": False, "reason": "no_expiry_date", "tenant_id": tenant_id}

    days_left = int((exp_ts - now) / 86400)
    warnings = []

    # Her uyarı penceresi için: daha önce gönderilmediyse gönderilmeli
    warning_sent = sub.get("warning_sent", {}) if isinstance(sub.get("warning_sent"), dict) else {}

    for window_name, window_seconds in (
        ("7d", EXPIRY_WARNING_7D),
        ("3d", EXPIRY_WARNING_3D),
        ("1d", EXPIRY_WARNING_1D),
    ):
        days = window_seconds // 86400
        in_window = 0 <= days_left <= days
        already_sent = warning_sent.get(window_name, False)
        warnings.append({
            "days": days,
            "window": window_name,
            "in_window": in_window,
            "send": in_window and not already_sent,
        })

    return {
        "ok": True,
        "tenant_id": tenant_id,
        "expires_at": exp_str,
        "days_left": days_left,
        "mode": sub.get("mode", "inactive"),
        "warnings": warnings,
    }


def mark_warning_sent(tenant_id: str, window: str) -> None:
    """Belirli bir uyarı penceresinin gönderildiği işaretlenir."""
    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}
    sub = subs.get(tenant_id)
    if not sub:
        return
    warning_sent = sub.get("warning_sent", {}) if isinstance(sub.get("warning_sent"), dict) else {}
    warning_sent[window] = True
    sub["warning_sent"] = warning_sent
    subs[tenant_id] = sub
    state["subscriptions"] = subs
    _save_state(state)


def check_expiry(tenant_id: str) -> dict[str, Any]:
    """Abonelik süresini kontrol et; dolmuşsa PASSIVE moda geç."""
    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}
    sub = subs.get(tenant_id)
    if not sub:
        return {"ok": False, "reason": "subscription_not_found", "tenant_id": tenant_id}

    now = time.time()
    exp_str = sub.get("expires_at", "")
    exp_ts = 0.0
    if exp_str:
        try:
            exp_ts = time.mktime(time.strptime(exp_str, "%Y-%m-%dT%H:%M:%SZ"))
        except ValueError:
            exp_ts = 0.0

    if exp_ts > 0 and now > exp_ts:
        sub["mode"] = "passive"
        subs[tenant_id] = sub
        state["subscriptions"] = subs
        _save_state(state)
        return {
            "ok": True,
            "tenant_id": tenant_id,
            "mode": "passive",
            "expired": True,
            "message": "Abonelik süresi doldu — PASSIVE mod",
        }

    return {
        "ok": True,
        "tenant_id": tenant_id,
        "mode": sub.get("mode", "inactive"),
        "expired": False,
        "expires_at": exp_str,
    }


def renew_subscription(tenant_id: str, payment_confirmed: bool = True) -> dict[str, Any]:
    """Aboneliği yenile (30 gün daha). Yalnızca ödeme teyitliyse."""
    if not payment_confirmed:
        return {"ok": False, "reason": "payment_not_confirmed", "tenant_id": tenant_id}

    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}
    sub = subs.get(tenant_id)
    if not sub:
        return {"ok": False, "reason": "subscription_not_found", "tenant_id": tenant_id}

    now = time.time()
    expires_at = now + SUBSCRIPTION_DAYS * 24 * 3600
    sub["mode"] = "active"
    sub["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at))
    sub["payment_confirmed"] = True
    sub["renewal_count"] = int(sub.get("renewal_count", 0)) + 1
    sub["last_renewal_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    subs[tenant_id] = sub
    state["subscriptions"] = subs
    _save_state(state)

    return {
        "ok": True,
        "tenant_id": tenant_id,
        "mode": "active",
        "renewal_count": sub["renewal_count"],
        "expires_at": sub["expires_at"],
        "message": "Abonelik yenilendi — checkpoint'ten devam ediliyor",
    }


def add_customer_memory(tenant_id: str, key: str, value: Any) -> None:
    """Müşteri hafıbine kayıt ekle (önceki rapor, sorun, ödeme durumu)."""
    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}
    sub = subs.get(tenant_id)
    if not sub:
        return
    memory = sub.get("customer_memory") if isinstance(sub.get("customer_memory"), dict) else {}
    memory[key] = value
    sub["customer_memory"] = memory
    subs[tenant_id] = sub
    state["subscriptions"] = subs
    _save_state(state)


def add_delivery_history(tenant_id: str, delivery: dict[str, Any]) -> None:
    """Teslimat geçmişine ekle."""
    state = _load_state()
    subs = state.get("subscriptions") if isinstance(state.get("subscriptions"), dict) else {}
    sub = subs.get(tenant_id)
    if not sub:
        return
    history = sub.get("delivery_history") if isinstance(sub.get("delivery_history"), list) else []
    history.append(delivery)
    sub["delivery_history"] = history[-50:]
    subs[tenant_id] = sub
    state["subscriptions"] = subs
    _save_state(state)


def customer_memory_summary(tenant_id: str) -> dict[str, Any]:
    """Müşteri hafızası özeti: rapor sayısı, önceki sorunlar, ödeme durumu."""
    sub = get_subscription(tenant_id)
    if not sub:
        return {"ok": False, "reason": "subscription_not_found", "tenant_id": tenant_id}

    history = sub.get("delivery_history") if isinstance(sub.get("delivery_history"), list) else []
    past_issues = [d for d in history if d.get("status") in ("degraded", "down", "failed")]

    return {
        "ok": True,
        "tenant_id": tenant_id,
        "mode": sub.get("mode", "inactive"),
        "payment_confirmed": sub.get("payment_confirmed", False),
        "delivery_count": len(history),
        "past_issues": past_issues[-5:],
        "last_delivery": history[-1] if history else None,
        "customer_memory": sub.get("customer_memory", {}),
        "renewal_count": sub.get("renewal_count", 0),
        "expires_at": sub.get("expires_at"),
    }


def self_test() -> int:
    # Create subscription
    sub = create_subscription("tenant_sub", 5000.0, "EUR", 30)
    assert sub["mode"] == "active", sub
    assert sub["amount_eur"] == 5000.0, sub

    # Check expiry (not expired yet)
    chk = check_expiry("tenant_sub")
    assert chk["expired"] is False, chk
    assert chk["mode"] == "active", chk

    # Confirm payment
    conf = confirm_payment("tenant_sub")
    assert conf["ok"] is True, conf

    # Add customer memory
    add_customer_memory("tenant_sub", "last_issue", "slow_dom")
    add_delivery_history(
        "tenant_sub",
        {"delivery_id": "VLA-1", "status": "delivered", "domain": "example.com"},
    )

    # Summary
    summary = customer_memory_summary("tenant_sub")
    assert summary["ok"] is True, summary
    assert summary["delivery_count"] == 1, summary
    assert summary["customer_memory"]["last_issue"] == "slow_dom", summary

    # Renew
    ren = renew_subscription("tenant_sub", payment_confirmed=True)
    assert ren["ok"] is True, ren
    assert ren["renewal_count"] == 1, ren

    print("SUBSCRIPTION_LIFECYCLE SELF-TEST OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())