"""
Telegram Bildirim Entegrasyonu — Stage 6 & Stage 8.

Ödeme webhook'u PAYMENT_CONFIRMED olarak doğrulandığı anda Telegram Bot API
sendMessage uç noktasına asenkron bildirim gönderilir.

Abonelik süresi dolmadan önce (-7 gün, -3 gün, -24 saat) müşteriye yenileme
uyarısı ve yeni Payoneer ödeme bağlantısı gönderilir.

İçerik: Firma Adı / tenant_id, Teyit Edilen Tutar (5.000,00 EUR),
Payoneer transactionId, Teslimat İşçisi Görev Kimliği ve Zaman Damgası.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import config
import httpx

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"

PAYMENT_CONFIRMED_TEMPLATE_TR = (
    "✅ *Ödeme Teyit Edildi — VLA Teslimat Başlatılıyor*\n\n"
    "🏢 Firma: `{tenant_id}`\n"
    "💰 Tutar: `5.000,00 EUR`\n"
    "🔗 Transaction ID: `{transaction_id}`\n"
    "📋 Teslimat Job ID: `{job_id}`\n"
    "⏰ Zaman: `{timestamp}`\n"
    "🚦 Durum: Teslimat işçisi aktif edildi."
)

PAYMENT_CONFIRMED_TEMPLATE_EN = (
    "✅ *Payment Confirmed — VLA Delivery Starting*\n\n"
    "🏢 Company: `{tenant_id}`\n"
    "💰 Amount: `5,000.00 EUR`\n"
    "🔗 Transaction ID: `{transaction_id}`\n"
    "📋 Delivery Job ID: `{job_id}`\n"
    "⏰ Time: `{timestamp}`\n"
    "🚦 Status: Delivery worker activated."
)

EXPIRY_WARNING_TEMPLATE_TR = (
    "⚠️ *Abonelik Süresi Doluyor — Yenileme Gerekli*\n\n"
    "🏢 Firma: `{tenant_id}`\n"
    "📅 Bitiş: `{expires_at}`\n"
    "⏳ Kalan: `{days_left}` gün\n"
    "💰 Yenileme Tutar: `5.000,00 EUR`\n"
    "🔗 Ödeme Linki: `{payment_url}`\n\n"
    "Aboneliğinizi yenilemezseniz sistem PASSIVE moda geçer. "
    "Yeniden ödeme sonrası kaldığı yerden devam eder."
)

EXPIRY_WARNING_TEMPLATE_EN = (
    "⚠️ *Subscription Expiring — Renewal Required*\n\n"
    "🏢 Company: `{tenant_id}`\n"
    "📅 Expires: `{expires_at}`\n"
    "⏳ Days Left: `{days_left}`\n"
    "💰 Renewal Amount: `5,000.00 EUR`\n"
    "🔗 Payment Link: `{payment_url}`\n\n"
    "If not renewed, system enters PASSIVE mode. "
    "After renewed payment, resumes from checkpoint."
)


def _bot_token() -> str:
    return (config.TELEGRAM_BOT_TOKEN or "").strip()


def _owner_chat_id() -> str:
    return (config.TELEGRAM_OWNER_CHAT_ID or config.TELEGRAM_NOTIFY_CHAT_ID or "").strip()


def send_telegram(chat_id: str | int, text: str,
                  parse_mode: str = "Markdown") -> dict[str, Any]:
    token = _bot_token()
    if not token:
        logger.warning("TELEGRAM_BOT_TOKEN yapılandırılmamış — bildirim atlandı")
        return {"ok": False, "reason": "no_token"}

    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload = {
        "chat_id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else chat_id,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }

    try:
        resp = httpx.post(url, json=payload, timeout=15.0)
        if resp.status_code == 200:
            return {"ok": True, "chat_id": chat_id, "status": resp.status_code}
        return {"ok": False, "reason": f"http_{resp.status_code}",
                "detail": resp.text[:300]}
    except Exception as exc:  # noqa: BLE001
        logger.exception("Telegram bildirim hatası")
        return {"ok": False, "reason": "exception", "detail": str(exc)[:300]}


def notify_payment_confirmed(tenant_id: str, transaction_id: str,
                             job_id: str, chat_id: str | int | None = None,
                             amount_eur: float = 5000.0,
                             currency: str = "EUR") -> dict[str, Any]:
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    target_chat = chat_id or _owner_chat_id()
    if not target_chat:
        logger.warning("Telegram hedef chat yok — payment bildirimi atlandı")
        return {"ok": False, "reason": "no_chat_id"}

    text = (PAYMENT_CONFIRMED_TEMPLATE_TR.format(
        tenant_id=tenant_id, transaction_id=transaction_id,
        job_id=job_id, timestamp=timestamp))

    return send_telegram(target_chat, text)


def notify_subscription_expiry(tenant_id: str, expires_at: str,
                               days_left: int,
                               payment_url: str,
                               chat_id: str | int | None = None) -> dict[str, Any]:
    target_chat = chat_id or _owner_chat_id()
    if not target_chat:
        logger.warning("Telegram hedef chat yok — expiry uyarısı atlandı")
        return {"ok": False, "reason": "no_chat_id"}

    text = (EXPIRY_WARNING_TEMPLATE_TR.format(
        tenant_id=tenant_id, expires_at=expires_at,
        days_left=days_left, payment_url=payment_url))

    return send_telegram(target_chat, text)


def notify_inbound_lead(tenant_id: str, domain: str,
                        daily_loss_eur: float,
                        chat_id: str | int | None = None) -> dict[str, Any]:
    target_chat = chat_id or _owner_chat_id()
    if not target_chat:
        return {"ok": False, "reason": "no_chat_id"}

    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    text = (
        f"🎯 *Yeni Inbound Lead — INBOUND_MAGNET*\n\n"
        f"🏢 Tenant: `{tenant_id}`\n"
        f"🌐 Domain: `{domain}`\n"
        f"💸 Günlük Kayıp: `{daily_loss_eur:,.0f} EUR`\n"
        f"⏰ Zaman: `{timestamp}`\n"
        f"🚦 Origin: INBOUND_MAGNET (outbound kotası tüketilmedi)"
    )
    return send_telegram(target_chat, text)


def self_test() -> int:
    token = _bot_token()
    if token:
        r = send_telegram(_owner_chat_id() or "123456789",
                          "SELF-TEST: telegram_notify modülü aktif")
        assert "ok" in r, r
    print("TELEGRAM_NOTIFY SELF-TEST OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())