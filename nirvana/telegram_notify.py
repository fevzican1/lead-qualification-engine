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
import threading
import time
from typing import Any

import config
import httpx

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"

PAYMENT_CONFIRMED_TEMPLATE_TR = (
    "⏳ *ÖDEME ONAYI BEKLENİYOR — Teslimat İşçisi HENÜZ BAŞLAMADI*\n\n"
    "🏢 Firma / Tenant: `{tenant_id}`\n"
    "💰 Tutar: `5.000,00 EUR`\n"
    "🔗 Transaction ID: `{transaction_id}`\n"
    "📋 Planlanan Teslimat: `{job_id}`\n"
    "⏰ Zaman: `{timestamp}`\n"
    "🚦 Durum: Ödeme teyidi patronun onayına bağlı. Teslimat işçisi (4 servis + final rapor) "
    "YALNIZCA patron e-postasındaki imzalı tek kullanımlık ONAYLA bağlantısı tıklanınca veya patron e-postasından gelen ONAYLA yanıtıyla başlar.\n"
    "📧 Onay e-postası: `{owner_email}` (Telegram yalnızca yedek bildirimdir)."
)

PAYMENT_CONFIRMED_TEMPLATE_EN = (
    "⏳ *PAYMENT APPROVAL REQUIRED — Delivery worker has NOT started yet*\n\n"
    "🏢 Company / Tenant: `{tenant_id}`\n"
    "💰 Amount: `5,000.00 EUR`\n"
    "🔗 Transaction ID: `{transaction_id}`\n"
    "📋 Planned delivery: `{job_id}`\n"
    "⏰ Time: `{timestamp}`\n"
    "🚦 Status: Payment confirmation depends on owner approval. Delivery worker runs ONLY "
    "after the signed single-use ONAYLA link in the owner email is clicked or the owner replies ONAYLA from the owner email:\n"
    "📧 Approval email: `{owner_email}` (Telegram is backup notification only)."
)

DELIVERY_STARTED_TEMPLATE_TR = (
    "✅ *Patron Onayı Alındı — Teslimat İşçisi Başladı*\n\n"
    "🏢 Firma / Tenant: `{tenant_id}`\n"
    "💰 Tutar: `5.000,00 EUR`\n"
    "🔗 Onay Referansı: `{transaction_id}`\n"
    "📋 Teslimat Job: `{job_id}`\n"
    "⏰ Zaman: `{timestamp}`\n"
    "🚦 Durum: 4 servis + final rapor otonom çalışıyor."
)

DELIVERY_STARTED_TEMPLATE_EN = (
    "✅ *Owner Approved — Delivery Worker Started*\n\n"
    "🏢 Company / Tenant: `{tenant_id}`\n"
    "💰 Amount: `5,000.00 EUR`\n"
    "🔗 Approval reference: `{transaction_id}`\n"
    "📋 Delivery job: `{job_id}`\n"
    "⏰ Time: `{timestamp}`\n"
    "🚦 Status: 4 services + final report running autonomously."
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


def _bot_token(target_chat: str | int | None = None) -> str:
    """Owner/admin hedefli bildirimler notify bot (@Devsolvebot) ile gider.

    Musteri sohbetleri satis botunu kullanir; patron bildirimleri bildirim
    botundan gonderilir (satis botu FLOOD/limit altinda kalsa bile onay
    bildirimi ulasir). Notify token yoksa satis botuna duser (fail-open).
    """
    main = (config.TELEGRAM_BOT_TOKEN or "").strip()
    notify = (config.TELEGRAM_NOTIFY_BOT_TOKEN or "").strip()
    try:
        target = int(str(target_chat)) if target_chat is not None else None
    except (TypeError, ValueError):
        target = None
    admin_ids: set[int] = set()
    for raw in (config.TELEGRAM_OWNER_CHAT_ID, config.TELEGRAM_NOTIFY_CHAT_ID,
                getattr(config, "WATCHDOG_CHAT_ID", "")):
        try:
            if str(raw or "").strip():
                admin_ids.add(int(str(raw).strip()))
        except (TypeError, ValueError):
            continue
    if target is not None and target in admin_ids and notify:
        return notify
    return main or notify


def _owner_chat_id() -> str:
    return (config.TELEGRAM_OWNER_CHAT_ID or config.TELEGRAM_NOTIFY_CHAT_ID or "").strip()


def send_telegram(chat_id: str | int, text: str,
                  parse_mode: str = "Markdown") -> dict[str, Any]:
    token = _bot_token(chat_id)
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


def _telegram_backup_async(target_chat: str | int | None, text: str) -> dict[str, Any]:
    """Telegram yedek bildirimi — daemon thread; floodwait/rate-limit AKISI BLOKLAMAZ."""
    if not target_chat:
        return {"queued": False, "reason": "no_chat_id"}

    def _run() -> None:
        try:
            result = send_telegram(target_chat, text)
            if not result.get("ok"):
                try:
                    import owner_notify as _on
                    plain = text.replace("*", "").replace("`", "")
                    _on.send(plain, high_priority=False)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001 — yedek kanal ana akisi asla bozmaz
            logger.debug("Telegram yedek bildirim hatasi", exc_info=True)

    threading.Thread(target=_run, name="tg-backup-notify", daemon=True).start()
    return {"queued": True, "chat_id": target_chat, "blocking": False}


def notify_payment_confirmed(tenant_id: str, transaction_id: str,
                             job_id: str, chat_id: str | int | None = None,
                             amount_eur: float = 5000.0,
                             currency: str = "EUR",
                             awaiting_approval: bool = True,
                             domain: str = "") -> dict[str, Any]:
    """Ödeme bildirimi — BİRİNCİL kanal e-posta (HMAC imzalı ONAYLA/İADE linki).

    Telegram yalnızca isteğe bağlı yedek bildirimdir; daemon thread ile gönderilir,
    FLOOD_WAIT / rate-limit beklemesi onay akışını asla bloklamaz.
    """
    email_result: dict[str, Any] = {"skipped": True, "sent": False}
    email_ready = False
    if awaiting_approval:
        try:
            import owner_email as _oe
            email_ready = bool(_oe.email_configured())
            chat_int = None
            try:
                if chat_id is not None and str(chat_id).lstrip("-").isdigit():
                    chat_int = int(chat_id)
            except (TypeError, ValueError):
                chat_int = None
            email_result = _oe.notify_payment_approval_email(
                tenant_id, domain=domain or "", chat_id=chat_int,
                reference=transaction_id, amount_eur=amount_eur, job_id=job_id)
        except Exception as exc:  # noqa: BLE001 — e-posta hatasi akisi durdurmaz
            logger.warning("Onay e-postasi gonderilemedi: %s", exc)
            email_result = {"sent": False, "detail": f"{type(exc).__name__}: {str(exc)[:120]}"}
    try:
        import owner_email as _oe2
        email_ready = email_ready or bool(_oe2.email_configured())
    except Exception:  # noqa: BLE001
        pass

    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    target_chat = chat_id or _owner_chat_id()
    template = (PAYMENT_CONFIRMED_TEMPLATE_TR if awaiting_approval
                else DELIVERY_STARTED_TEMPLATE_TR)
    text = template.format(
        tenant_id=tenant_id, transaction_id=transaction_id,
        job_id=job_id, timestamp=timestamp,
        owner_email=getattr(config, "OWNER_EMAIL", ""))
    tg_result: dict[str, Any] = {"queued": False, "reason": "telegram_backup_only_when_email_configured"}
    if email_ready and target_chat:
        tg_result = _telegram_backup_async(target_chat, text)
    email_ok = bool(email_result.get("sent")) if awaiting_approval else None
    result: dict[str, Any] = {
        "ok": bool(email_ok) if awaiting_approval else True,
        "email": {k: v for k, v in (email_result or {}).items() if k != "links"},
        "telegram": tg_result,
    }
    if awaiting_approval and not email_ok:
        result["reason"] = "approval_email_not_sent"
    return result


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