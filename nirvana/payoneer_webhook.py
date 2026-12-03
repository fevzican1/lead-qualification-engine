"""
Payoneer Webhook Handler — Stage 6: Ödeme Teyidi & Alarm.

HMAC-SHA256 imzalı webhook doğrulaması. İstemci yönlendirmesine (returnUrl)
güvenilmez; yalnızca imzalı webhook teyidi geçerlidir.
Ödeme teyitinden sonra teslimat motoru (stage 7) tetiklenir.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from typing import Any

import config
from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "payoneer_webhooks.json"
WEBHOOK_SECRET_ENV = "PAYONEER_WEBHOOK_SECRET"
REQUIRED_AMOUNT = 5000
REQUIRED_CURRENCY = "EUR"


def _webhook_secret() -> str:
    return config.PAYONEER_WEBHOOK_SECRET or ""


def verify_webhook_signature(
    payload: dict[str, Any],
    signature: str,
    secret: str | None = None,
) -> bool:
    """Payoneer webhook HMAC-SHA256 imza doğrulama."""
    sec = secret or _webhook_secret()
    if not sec:
        logger.warning("PAYONEER_WEBHOOK_SECRET yapılandırılmamış")
        return False

    payload_str = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    expected = hmac.new(sec.encode(), payload_str.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def validate_payment_amount(payload: dict[str, Any]) -> tuple[bool, str | None]:
    """Ödeme tutarının 5.000 EUR olduğundan emin ol."""
    amount = payload.get("amount", 0)
    currency = payload.get("currency", "")
    if amount != REQUIRED_AMOUNT:
        return False, f"invalid_amount: expected {REQUIRED_AMOUNT}, got {amount}"
    if currency != REQUIRED_CURRENCY:
        return False, f"invalid_currency: expected {REQUIRED_CURRENCY}, got {currency}"
    return True, None


def record_webhook(
    tenant_id: str,
    payload: dict[str, Any],
    signature: str,
    verified: bool,
) -> dict[str, Any]:
    """Webhook kaydını atomik olarak yaz."""
    state_path_obj = state_path(STATE_NAME)
    try:
        data = json.loads(state_path_obj.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            data = []
    except (OSError, ValueError):
        data = []

    record = {
        "tenant_id": tenant_id,
        "payload": payload,
        "signature": signature,
        "verified": verified,
        "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "webhook_id": f"WH-{int(time.time()*1000)}",
    }
    data.append(record)
    data = data[-1000:]

    tmp = state_path_obj.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(state_path_obj)
    return record


def process_webhook(
    tenant_id: str,
    payload: dict[str, Any],
    signature: str,
    secret: str | None = None,
) -> dict[str, Any]:
    """Tam webhook işleme hattı: imza + tutar + kayıt."""
    sig_ok = verify_webhook_signature(payload, signature, secret=secret)
    amount_ok, amount_err = validate_payment_amount(payload)

    verified = sig_ok and amount_ok

    record_webhook(tenant_id, payload, signature, verified)

    if not verified:
        reasons = []
        if not sig_ok:
            reasons.append("invalid_signature")
        if amount_err:
            reasons.append(amount_err)
        return {
            "ok": False,
            "verified": False,
            "reasons": reasons,
            "tenant_id": tenant_id,
        }

    return {
        "ok": True,
        "verified": True,
        "amount": payload.get("amount"),
        "currency": payload.get("currency"),
        "status": payload.get("status"),
        "tenant_id": tenant_id,
        "message": "Payoneer ödeme teyidi doğrulandı — teslimat motoru tetiklenebilir",
    }


def is_payment_confirmed(tenant_id: str) -> bool:
    """Tenant için en son onaylanmış webhook var mı?"""
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return False
        for rec in reversed(data):
            if rec.get("tenant_id") == tenant_id and rec.get("verified"):
                return True
        return False
    except (OSError, ValueError):
        return False


def self_test() -> int:
    secret = "test-secret-123"
    payload = {"amount": 5000, "currency": "EUR", "status": "ended", "reference": "ref-123"}

    # Doğru imza
    payload_str = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    sig = hmac.new(secret.encode(), payload_str.encode(), hashlib.sha256).hexdigest()
    result = process_webhook("tenant_x", payload, sig, secret=secret)
    assert result["ok"] is True, result
    assert result["verified"] is True, result

    # Yanlış imza
    result_bad = process_webhook("tenant_x", payload, "badsignature", secret=secret)
    assert result_bad["ok"] is False, result_bad
    assert result_bad["verified"] is False, result_bad

    # Yanlış tutar
    payload_wrong = dict(payload, amount=100)
    sig_wrong = hmac.new(secret.encode(), json.dumps(payload_wrong, sort_keys=True, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()
    result_wrong = process_webhook("tenant_x", payload_wrong, sig_wrong, secret=secret)
    assert result_wrong["ok"] is False, result_wrong

    # payment confirmed kontrolü
    assert is_payment_confirmed("tenant_x") is True
    assert is_payment_confirmed("tenant_y") is False

    print("PAYONEER_WEBHOOK SELF-TEST OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())