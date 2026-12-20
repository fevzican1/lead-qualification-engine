"""Patron e-posta onay/İADE kanalı — Telegram ve IMAP'tan bağımsız, floodwait'siz.

TEK yetkili mutasyon noktası: e-postadaki HMAC imzalı tek-kullanımlık
ONAYLA / İADE bağlantısının tıklanması (webchat_server `/owner/approval` ve
`/owner/refund` POST formu). Onay bu imzalı linkten doğrulanır ve atomik
olarak tek sefer tüketilir.

IMAP/Gmail okuma KALDIRILDI (Composio OAuth yerine yalnız SMTP App Password):
  * Gönderim  : SMTP (Gmail App Password) — `SMTP_PASSWORD` zorunlu.
  * Onay      : yalnızca imzalı web linki (GET formu + POST onayı).
  * Yanıt/okuma: YOK (gelen kutusu okunmaz; okuma/silme izni verilmez).

Başka hiçbir tetikleyici (Telegram komutu, HTTP çağrısı, cron) fulfillment_ready
veya iade durumunu değiştirmez. Telegram yalnızca isteğe bağlı yedek bildirimdir.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html as _html
import json
import logging
import os
import secrets
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import config
from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "owner_email.json"
OUTBOX_DIRNAME = "email_outbox"
_LOCK = threading.RLock()
ACTIONS = ("approve", "refund")


def _empty_state() -> dict[str, Any]:
    return {"pending": {}, "actions": [], "used_jti": {}, "processed_messages": {},
            "email_log": [], "last_poll_at": ""}


def _load() -> dict[str, Any]:
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key, default in _empty_state().items():
                if not isinstance(data.get(key), type(default)):
                    data[key] = default
            return data
    except (OSError, ValueError):
        pass
    return _empty_state()


def _save(data: dict[str, Any]) -> None:
    p = state_path(STATE_NAME)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def _outbox_dir() -> Path:
    p = state_path(STATE_NAME).parent / OUTBOX_DIRNAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def _now() -> int:
    return int(time.time())


def _iso(ts: float | int | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def _secret() -> str:
    sec = str(getattr(config, "APPROVAL_LINK_SECRET", "") or "").strip()
    if not sec:
        sec = str(getattr(config, "TENANT_STAGE_HMAC_SECRET", "") or "").strip()
    if not sec:
        sec = str(os.getenv("TENANT_STAGE_HMAC_SECRET") or os.getenv("APPROVAL_LINK_SECRET") or "").strip()
    if not sec:
        raise RuntimeError("APPROVAL_LINK_SECRET / TENANT_STAGE_HMAC_SECRET tanimli degil")
    return sec


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _sign(payload_b64: str) -> str:
    return hmac.new(_secret().encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()


def sign_action_token(
    *,
    tenant_id: str,
    domain: str,
    chat_id: int | None,
    action: str,
    reference: str = "",
    ttl: int | None = None,
    now: int | None = None,
    jti: str | None = None,
) -> str:
    if action not in ACTIONS:
        raise ValueError(f"bilinmeyen aksiyon: {action}")
    issued = int(now if now is not None else _now())
    ttl_s = int(ttl if ttl is not None else getattr(config, "APPROVAL_LINK_TTL_SECONDS", 7 * 86400) or 7 * 86400)
    payload = {
        "t": str(tenant_id or "").strip(),
        "d": str(domain or "").strip(),
        "c": int(chat_id or 0),
        "a": action,
        "r": str(reference or ""),
        "iat": issued,
        "exp": issued + max(60, ttl_s),
        "jti": str(jti or secrets.token_urlsafe(12)),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    body = _b64e(raw)
    return f"{body}.{_sign(body)}"


def verify_action_token(token: str, *, expected_action: str | None = None) -> tuple[bool, dict[str, Any], str]:
    raw = str(token or "").strip()
    if not raw or "." not in raw:
        return False, {}, "token_absent"
    body, sig = raw.rsplit(".", 1)
    try:
        expected = _sign(body)
    except Exception as exc:  # noqa: BLE001
        return False, {}, f"secret_error: {exc}"
    if not hmac.compare_digest(sig.strip().lower(), expected):
        return False, {}, "signature_mismatch"
    try:
        payload = json.loads(_b64d(body).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return False, {}, "payload_corrupt"
    if not isinstance(payload, dict):
        return False, {}, "payload_invalid"
    if expected_action and str(payload.get("a") or "") != expected_action:
        return False, payload, "action_mismatch"
    if int(payload.get("exp") or 0) <= _now():
        return False, payload, "expired"
    if not str(payload.get("t") or "").strip():
        return False, payload, "tenant_missing"
    return True, payload, "ok"


def is_used(jti: str) -> bool:
    with _LOCK:
        return str(jti or "") in (_load().get("used_jti") or {})


def _consume(jti: str, payload: dict[str, Any], source: str) -> tuple[bool, str]:
    jti_s = str(jti or "")
    if not jti_s:
        return False, "jti_missing"
    with _LOCK:
        data = _load()
        used = data.get("used_jti") or {}
        if jti_s in used:
            return False, "already_used"
        now = _now()
        used = {k: v for k, v in used.items()
                if now - int((v or {}).get("used_epoch") or 0) < 30 * 86400}
        used[jti_s] = {"used_at": _iso(now), "used_epoch": now,
                       "action": payload.get("a"), "tenant": payload.get("t"),
                       "source": source}
        data["used_jti"] = used
        _save(data)
    return True, "consumed"


def _release(jti: str) -> None:
    """Basarisiz aksiyon durumunda tek-kullanimlik jti'yi geri birak (retry'e izin)."""
    jti_s = str(jti or "")
    if not jti_s:
        return
    with _LOCK:
        data = _load()
        used = data.get("used_jti") or {}
        if jti_s in used:
            used.pop(jti_s, None)
            data["used_jti"] = used
            _save(data)


def _base_url() -> str:
    """Onay linki tabani: canli HTTPS tunel URL'si (public_url.txt) varsa o,
    yoksa config.PUBLIC_BASE_URL. Boylece OCI 80/443 kapali olsa da link tiklanir."""
    try:
        p = state_path("public_url.txt")
        if p.exists():
            url = p.read_text(encoding="utf-8").strip()
            if url.startswith("http://") or url.startswith("https://"):
                return url.rstrip("/")
    except Exception:  # noqa: BLE001
        pass
    return str(getattr(config, "PUBLIC_BASE_URL", "") or "http://141.253.112.81:8765").rstrip("/")


def approval_links(
    tenant_id: str,
    *,
    domain: str = "",
    chat_id: int | None = None,
    reference: str = "",
    ttl: int | None = None,
) -> dict[str, Any]:
    approve = sign_action_token(tenant_id=tenant_id, domain=domain, chat_id=chat_id,
                                action="approve", reference=reference, ttl=ttl)
    refund = sign_action_token(tenant_id=tenant_id, domain=domain, chat_id=chat_id,
                               action="refund", reference=reference, ttl=ttl)
    base = _base_url()
    ok_a, pa, _ = verify_action_token(approve, expected_action="approve")
    return {
        "approve_token": approve,
        "refund_token": refund,
        "approve_url": f"{base}/owner/approval?token={quote(approve, safe='')}",
        "refund_url": f"{base}/owner/refund?token={quote(refund, safe='')}",
        "expires_at": _iso(pa.get("exp")) if ok_a else "",
    }


# --------------------------------------------------------------------------- #
# E-posta gönderimi (Resend HTTP -> SMTP -> sendmail -> direct MX)
# --------------------------------------------------------------------------- #
def _store_eml(msg: EmailMessage) -> str:
    try:
        name = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{secrets.token_hex(4)}.eml"
        (_outbox_dir() / name).write_bytes(msg.as_bytes())
        return name
    except Exception:  # noqa: BLE001
        logger.warning("eml outbox yazilamadi", exc_info=True)
        return ""


def _log_email(result: dict[str, Any]) -> None:
    try:
        with _LOCK:
            data = _load()
            log = data.get("email_log") or []
            log.append(result)
            data["email_log"] = log[-200:]
            _save(data)
    except Exception:  # noqa: BLE001
        logger.debug("email_log yazilamadi", exc_info=True)


def _smtp_send(msg: EmailMessage, *, host: str, port: int, user: str, password: str) -> None:
    ctx = ssl.create_default_context()
    if int(port) == 465:
        with smtplib.SMTP_SSL(host, int(port), timeout=20, context=ctx) as smtp:
            if user and password:
                smtp.login(user, password)
            smtp.send_message(msg)
        return
    with smtplib.SMTP(host, int(port), timeout=20) as smtp:
        smtp.ehlo()
        try:
            smtp.starttls(context=ctx)
            smtp.ehlo()
        except smtplib.SMTPException:
            pass
        if user and password:
            smtp.login(user, password)
        smtp.send_message(msg)


def _direct_mx_send(msg: EmailMessage, to_addr: str) -> None:
    """Kimlik dogrulamasiz son care: alici MX'ine port 25 (gmail icin Google MX)."""
    mx = str(getattr(config, "MAIL_DIRECT_MX_HOST", "") or "").strip()
    if not mx and to_addr.lower().endswith("@gmail.com"):
        mx = "gmail-smtp-in.l.google.com"
    if not mx:
        raise RuntimeError("direct_mx_unavailable")
    with smtplib.SMTP(mx, 25, timeout=20) as smtp:
        smtp.ehlo("devsolvev2.com")
        smtp.send_message(msg)


def send_owner_email(
    subject: str,
    body_text: str,
    body_html: str | None = None,
    *,
    to_addr: str | None = None,
    kind: str = "owner",
) -> dict[str, Any]:
    """Patron adresine e-posta gönder. ASLA exception firlatmaz; sonuc sozlugu doner."""
    to = str(to_addr or getattr(config, "OWNER_EMAIL", "") or "").strip()
    from_addr = str(getattr(config, "SMTP_FROM", "") or getattr(config, "SENDER_EMAIL", "")
                    or "hello@devsolvev2.com").strip()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr if "<" in from_addr else f"DevSolve <{from_addr}>"
    msg["To"] = to
    msg["Date"] = formatdate(localtime=False)
    dom = from_addr.split("@")[-1].strip(">") if "@" in from_addr else "devsolvev2.com"
    msg["Message-ID"] = make_msgid(domain=dom)
    msg["Reply-To"] = str(getattr(config, "OWNER_EMAIL", to) or to)
    msg.set_content(body_text, subtype="plain", charset="utf-8")
    if body_html:
        msg.add_alternative(body_html, subtype="html", charset="utf-8")
    eml = _store_eml(msg)
    result: dict[str, Any] = {
        "ok": False, "sent": False, "to": to, "subject": subject, "kind": kind,
        "transport": None, "detail": "", "eml": eml, "at": _iso(),
    }
    if not to or "@" not in to:
        result["detail"] = "invalid_recipient"
        _log_email(result)
        return result

    errors: list[str] = []
    api_key = str(getattr(config, "RESEND_API_KEY", "") or "").strip()
    if api_key:
        try:
            import httpx
            payload = {"from": msg["From"], "to": [to], "subject": subject, "text": body_text}
            if body_html:
                payload["html"] = body_html
            resp = httpx.post("https://api.resend.com/emails",
                              headers={"Authorization": f"Bearer {api_key}"},
                              json=payload, timeout=20.0)
            if resp.status_code in (200, 201):
                result.update(ok=True, sent=True, transport="resend",
                              detail=str(resp.json().get("id") or "sent"))
                _log_email(result)
                return result
            errors.append(f"resend_http_{resp.status_code}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"resend:{type(exc).__name__}")

    smtp_pass = str(getattr(config, "SMTP_PASSWORD", "") or "").strip()
    if smtp_pass:
        try:
            _smtp_send(msg, host=str(getattr(config, "SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com"),
                       port=int(getattr(config, "SMTP_PORT", 465) or 465),
                       user=str(getattr(config, "SMTP_USER", "") or ""), password=smtp_pass)
            result.update(ok=True, sent=True, transport="smtp", detail="sent")
            _log_email(result)
            return result
        except Exception as exc:  # noqa: BLE001
            errors.append(f"smtp:{type(exc).__name__}:{str(exc)[:80]}")

    try:
        import shutil as _sh
        import subprocess as _sp
        sendmail = _sh.which("sendmail")
        if sendmail:
            proc = _sp.run([sendmail, "-t"], input=msg.as_bytes(), capture_output=True, timeout=20)
            if proc.returncode == 0:
                result.update(ok=True, sent=True, transport="sendmail", detail="sent")
                _log_email(result)
                return result
            errors.append(f"sendmail_rc_{proc.returncode}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"sendmail:{type(exc).__name__}")

    if str(getattr(config, "MAIL_DIRECT_MX_HOST", "") or "").strip():
        try:
            _direct_mx_send(msg, to)
            result.update(ok=True, sent=True, transport="direct_mx", detail="accepted_by_mx")
            _log_email(result)
            return result
        except Exception as exc:  # noqa: BLE001
            errors.append(f"direct_mx:{type(exc).__name__}:{str(exc)[:80]}")

    result["detail"] = "; ".join(errors) or "no_transport_configured"
    _log_email(result)
    logger.warning("Patron e-postasi gonderilemedi (%s): %s", kind, result["detail"])
    return result


# --------------------------------------------------------------------------- #
# Mutasyon: onay / iade (TEK yetkili yol)
# --------------------------------------------------------------------------- #
def _resolve_context(tenant_id: str, domain: str = "", chat_id: int | None = None) -> dict[str, Any]:
    dom = str(domain or "").strip()
    chat = int(chat_id) if chat_id else 0
    try:
        from nirvana.b2b_orchestrator import orchestrator
        orch = orchestrator()
        rec = orch._stage_machine.get_state(tenant_id) or {}
        tstate = ((orch._state.get("tenants") or {}).get(tenant_id) or {})
        dom = dom or str(rec.get("customer_domain") or tstate.get("domain") or "")
        if not chat:
            chat = int(rec.get("customer_chat_id") or tstate.get("chat_id") or 0)
    except Exception:  # noqa: BLE001
        pass
    return {"domain": dom, "chat_id": chat}


def _apply_action(payload: dict[str, Any], *, source: str) -> dict[str, Any]:
    tenant = str(payload.get("t") or "").strip()
    action = str(payload.get("a") or "").strip()
    ctx = _resolve_context(tenant, str(payload.get("d") or ""), payload.get("c") or None)
    domain = ctx["domain"]
    chat = int(ctx["chat_id"] or 0)
    out: dict[str, Any] = {"ok": False, "tenant_id": tenant, "action": action,
                           "domain": domain, "chat_id": chat, "source": source}
    if action == "approve":
        try:
            from nirvana.b2b_orchestrator import orchestrator
            res = orchestrator().approve_delivery(tenant, chat_id=chat or None, domain=domain or None)
        except Exception as exc:  # noqa: BLE001
            logger.exception("E-posta ONAYLA uygulanamadi tenant=%s", tenant)
            out["reason"] = f"approve_error:{type(exc).__name__}:{str(exc)[:160]}"
            return out
        out["ok"] = bool(res.get("ok"))
        out["result"] = res
        out["reason"] = "" if out["ok"] else str(res.get("reason") or "approve_failed")
        return out
    if action == "refund":
        try:
            import telegram_sessions as _ts
            if not chat:
                out["reason"] = "chat_missing"
                return out
            _ts.mark_refund(int(chat))
            try:
                from nirvana.b2b_orchestrator import orchestrator, _load_pipeline_state
                orch = orchestrator()
                # Bayat in-memory state'i tazele (refund mutasyonu oncesi).
                orch._state = _load_pipeline_state()
                tstate = orch._state.setdefault("tenants", {}).setdefault(tenant, {})
                tstate["delivery_approved"] = False
                tstate["refunded"] = True
                tstate["refunded_at"] = _iso()
                tstate["patron_approval_pending"] = False
                try:
                    from nirvana.b2b_orchestrator import _save_pipeline_state
                    _save_pipeline_state(orch._state)
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                logger.debug("orchestrator iade durumu guncellenemedi", exc_info=True)
            out["ok"] = True
            out["reason"] = "refund_applied"
            out["fulfillment_ready"] = bool(_ts.fulfillment_ready(int(chat)))
            out["is_refunded"] = bool(_ts.is_refunded(int(chat)))
        except Exception as exc:  # noqa: BLE001
            logger.exception("E-posta IADE uygulanamadi tenant=%s", tenant)
            out["reason"] = f"refund_error:{type(exc).__name__}:{str(exc)[:160]}"
        return out
    out["reason"] = "unknown_action"
    return out


def _record_action(out: dict[str, Any], payload: dict[str, Any]) -> None:
    try:
        with _LOCK:
            data = _load()
            acts = data.get("actions") or []
            acts.append({**{k: v for k, v in out.items() if k != "result"},
                         "jti": payload.get("jti"), "at": _iso()})
            data["actions"] = acts[-300:]
            _save(data)
    except Exception:  # noqa: BLE001
        logger.debug("action kaydi yazilamadi", exc_info=True)


def _send_action_confirmation(out: dict[str, Any]) -> None:
    try:
        if out.get("action") == "approve" and out.get("ok"):
            subject = f"✅ ONAY ALINDI — {out['tenant_id']} teslimatı başlatıldı"
            body = (f"Tenant: {out['tenant_id']}\nDomain: {out.get('domain') or '-'}\n"
                    f"Müşteri chat: {out.get('chat_id')}\n"
                    "Durum: fulfillment_ready=True — 4 çekirdek servis + teslimat işçisi başlatıldı.\n"
                    f"Zaman: {_iso()}\n")
        elif out.get("action") == "refund" and out.get("ok"):
            subject = f"🛑 İADE UYGULANDI — {out['tenant_id']} teslimatı durduruldu"
            body = (f"Tenant: {out['tenant_id']}\nDomain: {out.get('domain') or '-'}\n"
                    f"Müşteri chat: {out.get('chat_id')}\n"
                    "Durum: fulfillment_ready=False — teslimat durduruldu.\n"
                    f"Zaman: {_iso()}\n")
        else:
            return
        send_owner_email(subject, body, kind="action_confirmation")
    except Exception:  # noqa: BLE001
        logger.debug("onay/iade teyit e-postasi gonderilemedi", exc_info=True)


def execute_owner_action(
    token: str,
    *,
    expected_action: str | None = None,
    source: str = "signed_link",
) -> dict[str, Any]:
    """İmzalı tek-kullanımlık link tıklamasını uygula (webchat POST route'u çağırır)."""
    ok, payload, reason = verify_action_token(token, expected_action=expected_action)
    if not ok:
        return {"ok": False, "reason": reason, "stage": "verify"}
    claimed, why = _consume(str(payload.get("jti") or ""), payload, source)
    if not claimed:
        return {"ok": False, "reason": why, "stage": "consume",
                "tenant_id": payload.get("t"), "action": payload.get("a")}
    out = _apply_action(payload, source=source)
    if not out.get("ok"):
        # Aksiyon basarisizsa jti'yi geri birak: kullanici ayni imzali linki
        # tekrar tiklayarak yeniden deneyebilsin (basarili onayda kalici tuketim).
        _release(str(payload.get("jti") or ""))
        return out
    _record_action(out, payload)
    _send_action_confirmation(out)
    return out


# --------------------------------------------------------------------------- #
# E-posta bildirimi: ONAYLA + İADE bağlantıları
# --------------------------------------------------------------------------- #
def _remember_pending(tenant_id: str, info: dict[str, Any]) -> dict[str, Any]:
    with _LOCK:
        data = _load()
        pending = data.get("pending") or {}
        pending[tenant_id] = info
        data["pending"] = pending
        _save(data)
    return info


def pending_for(tenant_id: str) -> dict[str, Any]:
    with _LOCK:
        return dict((_load().get("pending") or {}).get(str(tenant_id or "")) or {})


def notify_payment_approval_email(
    tenant_id: str,
    *,
    domain: str = "",
    chat_id: int | None = None,
    reference: str = "",
    amount_eur: float = 5000.0,
    job_id: str = "",
    payoneer_url: str = "",
    requested_by: str = "payment",
) -> dict[str, Any]:
    """Patron adresine tenant + domain + 5.000 € Payoneer referansı + imzalı linkler."""
    ctx = _resolve_context(tenant_id, domain, chat_id)
    dom = ctx["domain"] or domain
    chat = int(ctx["chat_id"] or chat_id or 0)
    links = approval_links(tenant_id, domain=dom, chat_id=chat, reference=reference)
    pay = payoneer_url or str(getattr(config, "PAYONEER_PAYMENT_URL", "") or "")
    subject = f"🔐 ONAY GEREKİYOR — {tenant_id} / {dom or '-'} — 5.000 € Payoneer"
    text = (
        "DevSolve — PATRON ÖDEME ONAYI\n"
        "================================\n"
        f"Tenant        : {tenant_id}\n"
        f"Domain        : {dom or '-'}\n"
        f"Müşteri chat  : {chat or '-'}\n"
        "Tutar         : 5.000,00 EUR (sabit Payoneer referansı)\n"
        f"Referans      : {reference or '-'}\n"
        f"Job           : {job_id or '-'}\n"
        f"Payoneer link : {pay or '-'}\n\n"
        "TESLİMAT İŞÇİSİ HENÜZ BAŞLAMADI (fulfillment_ready=False).\n"
        "Onay YALNIZCA aşağıdaki imzalı tek-kullanımlık bağlantının tıklanması\n"
        "ile verilir (Gmail yanıt/OAuth okuma yok):\n\n"
        f"✅ ONAYLA (teslimatı başlat):\n{links['approve_url']}\n\n"
        f"🛑 İADE (teslimatı durdur / iade):\n{links['refund_url']}\n\n"
        f"Bağlantı geçerliliği: {links['expires_at']} (7 gün, tek kullanım).\n"
        "Yalnızca bu imzalı tıklama fulfillment_ready=True yapar (tek kullanım).\n"
        f"Gönderim: {_iso()}\n"
    )
    html = (
        "<!DOCTYPE html><html lang=\"tr\"><head><meta charset=\"UTF-8\"></head>"
        "<body style=\"font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:680px;margin:24px auto;padding:0 16px\">"
        "<h2>🔐 Patron Ödeme Onayı Gerekli</h2>"
        "<table style=\"border-collapse:collapse;width:100%\">"
        f"<tr><td style=\"padding:6px 10px;border:1px solid #e5e7eb\"><b>Tenant</b></td><td style=\"padding:6px 10px;border:1px solid #e5e7eb\">{_html.escape(tenant_id)}</td></tr>"
        f"<tr><td style=\"padding:6px 10px;border:1px solid #e5e7eb\"><b>Domain</b></td><td style=\"padding:6px 10px;border:1px solid #e5e7eb\">{_html.escape(dom or '-')}</td></tr>"
        f"<tr><td style=\"padding:6px 10px;border:1px solid #e5e7eb\"><b>Müşteri chat</b></td><td style=\"padding:6px 10px;border:1px solid #e5e7eb\">{chat or '-'}</td></tr>"
        f"<tr><td style=\"padding:6px 10px;border:1px solid #e5e7eb\"><b>Tutar</b></td><td style=\"padding:6px 10px;border:1px solid #e5e7eb\">5.000,00 EUR (Payoneer referansı: {_html.escape(reference or '-')})</td></tr>"
        f"<tr><td style=\"padding:6px 10px;border:1px solid #e5e7eb\"><b>Payoneer</b></td><td style=\"padding:6px 10px;border:1px solid #e5e7eb\">{_html.escape(pay or '-')}</td></tr>"
        "</table>"
        "<p><b>Teslimat işçisi HENÜZ BAŞLAMADI</b> (fulfillment_ready=False). Onay yalnızca imzalı "
        "tek kullanımlık bağlantı tıklaması ile verilir (yanıt/OAuth okuma yok).</p>"
        "<p style=\"margin:24px 0\">"
        f"<a href=\"{links['approve_url']}\" style=\"display:inline-block;padding:14px 28px;background:#059669;color:#fff;border-radius:8px;text-decoration:none;font-weight:700;margin-right:12px\">✅ ONAYLA — Teslimatı Başlat</a>"
        f"<a href=\"{links['refund_url']}\" style=\"display:inline-block;padding:14px 28px;background:#dc2626;color:#fff;border-radius:8px;text-decoration:none;font-weight:700\">🛑 İADE — Teslimatı Durdur</a>"
        "</p>"
        "<p style=\"font-size:12px;color:#6b7280\">Bağlantılar 7 gün geçerlidir ve tek kullanımlıktır. "
        "Yalnızca tıklayarak onaylayın.</p>"
        f"<p style=\"font-size:12px;color:#6b7280\">Gönderim: {_iso()}</p></body></html>"
    )
    sent = send_owner_email(subject, text, html, kind=f"payment_approval:{tenant_id}")
    info = {
        "tenant_id": tenant_id, "domain": dom, "chat_id": chat,
        "reference": reference, "amount_eur": float(amount_eur or 5000),
        "job_id": job_id, "approve_token": links["approve_token"],
        "refund_token": links["refund_token"], "expires_at": links["expires_at"],
        "sent_at": _iso(), "sent": bool(sent.get("sent")),
        "transport": sent.get("transport"), "detail": sent.get("detail"),
        "requested_by": requested_by,
    }
    _remember_pending(tenant_id, info)
    return {**sent, "links": links, "pending": info}


def request_refund_email(
    chat_id: int,
    *,
    tenant_hint: str = "",
    requested_by: str = "customer",
) -> dict[str, Any]:
    """Müşteri iade talebi -> patrona İADE imzalı bağlantılı e-posta (mutasyon YOK)."""
    tenant = str(tenant_hint or "").strip()
    domain = ""
    if not tenant:
        try:
            from nirvana.b2b_orchestrator import orchestrator
            orch = orchestrator()
            for tid, tstate in (orch._state.get("tenants") or {}).items():
                rec = orch._stage_machine.get_state(tid) or {}
                if int(rec.get("customer_chat_id") or 0) == int(chat_id):
                    tenant = tid
                    domain = str(rec.get("customer_domain") or (tstate or {}).get("domain") or "")
                    break
        except Exception:  # noqa: BLE001
            pass
    if not tenant:
        tenant = f"chat_{int(chat_id)}"
    links = approval_links(tenant, domain=domain, chat_id=int(chat_id), reference="refund-request")
    who = ""
    try:
        import telegram_sessions as _ts
        row = _ts._row(int(chat_id))
        who = str(row.get("company") or row.get("host") or "")
    except Exception:  # noqa: BLE001
        pass
    subject = f"🛑 İADE TALEBİ — {tenant} / {domain or '-'} — 5.000 €"
    text = (
        "DevSolve — PATRON İADE ONAYI\n"
        "================================\n"
        f"Tenant        : {tenant}\n"
        f"Domain        : {domain or '-'}\n"
        f"Müşteri chat  : {int(chat_id)}\n"
        f"Müşteri       : {who or '-'}\n"
        f"Talep kaynağı : {requested_by}\n"
        "Tutar         : 5.000,00 EUR\n\n"
        "Teslimat HENÜZ DURDURULMADI. İadeyi uygulamak için imzalı tek kullanımlık\n"
        "bağlantıyı tıklayın (yanıt/OAuth okuma yok):\n\n"
        f"🛑 İADE (teslimatı durdur):\n{links['refund_url']}\n\n"
        f"✅ ONAYLA (mevcut onayı yenile):\n{links['approve_url']}\n\n"
        f"Bağlantı geçerliliği: {links['expires_at']} (tek kullanım).\n"
        f"Gönderim: {_iso()}\n"
    )
    sent = send_owner_email(subject, text, kind=f"refund_request:{tenant}")
    _remember_pending(tenant, {
        "tenant_id": tenant, "domain": domain, "chat_id": int(chat_id),
        "reference": "refund-request", "approve_token": links["approve_token"],
        "refund_token": links["refund_token"], "expires_at": links["expires_at"],
        "sent_at": _iso(), "sent": bool(sent.get("sent")), "transport": sent.get("transport"),
        "detail": sent.get("detail"), "requested_by": requested_by,
    })
    return {**sent, "links": links, "tenant_id": tenant, "domain": domain, "chat_id": int(chat_id)}


# --------------------------------------------------------------------------- #
# E-posta yanıtı ile onay/iade KALDIRILDI (web-link-only politika).
#
# Owner artık ana Gmail hesabına okuma/silme izni vermek istemiyor; bu yüzden
# IMAP gelen-kutusu okuma (poll_owner_replies) ve `ONAYLA <tenant>` yanıt
# e-postası mutasyon yolu (approve_by_email_reply) tamamen çıkarıldı.
# Tek meşru onay/iade yolu: imzalı web linki (`execute_owner_action`).
# --------------------------------------------------------------------------- #


def approve_by_email_reply(
    tenant_id: str,
    action: str,
    *,
    sender: str,
    message_id: str = "",
) -> dict[str, Any]:
    """KALDIRILDI — web-link-only politika: bu yanıt-yolu artık mutasyon yapmaz.

    Tek meşru onay/iade: imzalı web linki (execute_owner_action -> webchat POST).
    İmza sabit kalsın diye kimlik doğrulama mutasyonunu reddeder.
    """
    raise NotImplementedError("approve_by_email_reply kaldirildi: tek kanal imzali web linki")


def poll_owner_replies(*, timeout: float = 15.0) -> dict[str, Any]:
    """KALDIRILDI — IMAP gelen-kutusu okunmuyor (web-link-only politika).

    Bu fonksiyon artık hiçbir ağ bağlantısı açmaz; sadece kayıt amaçlı tutulur
    (eski çağrı noktaları fail-open davransın). Gerçek onay/iade imzalı web
    linkinden (`execute_owner_action`) alınır.
    """
    return {"ok": True, "reason": "imap_disabled_web_link_only", "processed": 0}


def email_configured() -> bool:
    return bool(str(getattr(config, "SMTP_PASSWORD", "") or "").strip()
                or str(getattr(config, "RESEND_API_KEY", "") or "").strip())


def status() -> dict[str, Any]:
    data = _load()
    log = data.get("email_log") or []
    return {
        "ok": True,
        "owner_email": getattr(config, "OWNER_EMAIL", ""),
        "transport_ready": email_configured(),
        "smtp_host": getattr(config, "SMTP_HOST", ""),
        "approval_mode": "web_link_only",
        "pending": len(data.get("pending") or {}),
        "used_links": len(data.get("used_jti") or {}),
        "actions": len(data.get("actions") or []),
        "last_email": log[-1] if log else {},
    }
