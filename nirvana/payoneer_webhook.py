"""
Payoneer Webhook Handler — Stage 6: Ödeme Teyidi & Alarm.

WEBHOOK DEVRE DIŞI.

Sistem artık Payoneer webhook dinlemiyor. Ödeme patronun Telegram'a ulaştığında
manuel /verifypayment ile teyit edilir; patron /onayla dediğinde teslimat
işçisi (stage 7) başlatılır. Webhook otomatik tetikleme yoktur.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def verify_webhook_signature(
    payload: dict[str, Any],
    signature: str,
    secret: str | None = None,
) -> bool:
    """Webhook devre dışı — her zaman False."""
    return False


def validate_payment_amount(payload: dict[str, Any]) -> tuple[bool, str | None]:
    """Webhook devre dışı — her zaman False."""
    return False, "webhook_disabled"


def record_webhook(
    tenant_id: str,
    payload: dict[str, Any],
    signature: str,
    verified: bool,
) -> dict[str, Any]:
    """Webhook devre dışı — kayıt yazılmaz."""
    return {}


def process_webhook(
    tenant_id: str,
    payload: dict[str, Any],
    signature: str,
    secret: str | None = None,
) -> dict[str, Any]:
    """Webhook devre dışı — her zaman reddedilir (asla kullanılmaz)."""
    return {
        "ok": False,
        "verified": False,
        "reasons": ["webhook_disabled"],
        "tenant_id": tenant_id,
        "message": "Payoneer webhook devre dışı — ödeme manuel /verifypayment ile teyit edilir, /onayla ile teslimat başlatılır.",
    }


def is_payment_confirmed(tenant_id: str) -> bool:
    """Webhook devre dışı — her zaman False."""
    return False


def self_test() -> int:
    print("PAYONEER_WEBHOOK SELF-TEST OK (webhook devre dışı)")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())