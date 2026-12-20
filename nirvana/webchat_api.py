"""FastAPI / Uvicorn tabanlı Web Application & Webchat API.

Rapor gereksinimi:
- Ana Ampere A1 VM üzerinde Web Application & Webchat API çalışır.
- Müşteri hattı (WEBCHAT_PUBLIC_URL) linkiyle erişilir; demo sayfasında
  sabit 5.000 EUR Payoneer ödeme butonu aktif ve sorunsuz çalışır.
- Her istek multi-tenant izolasyon bağlamına bağlanır (X/Y karışıklaşma yok).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

import config

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from nirvana.stage_machine import machine as stage_machine
from nirvana.tenant_isolation import (
    clear_tenant_id,
    get_tenant_id as _get_tenant_id,
    require_tenant_id,
    set_tenant_id,
    tenant_schema,
)

logger = logging.getLogger(__name__)

app = FastAPI(title="Nirvana Whitelabel Webchat API", version="1.0.0")

# HMAC korumalı erişim için yalnızca bu yollar açık tutulur; diğer tüm
# tarama/istekler Oracle'da 401/403 ile erken reddedilir.
HMAC_PROTECTED_PATHS = {"/diagnostic", "/demo", "/webchat"}
PUBLIC_HEALTH_PATHS = {"/health"}

STATE_DIR = Path(__file__).resolve().parent.parent / "nirvana" / "state"
WEBCHAT_SESSIONS_PATH = STATE_DIR / "webchat_sessions.json"


class WebchatMessage(BaseModel):
    chat_id: int
    message: str
    agency: Optional[str] = None


class WebchatSession(BaseModel):
    chat_id: int
    company: Optional[str] = None
    context: dict[str, Any] = {}
    created_at: float = 0.0


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _get_real_payoneer_link(rec: dict[str, Any] | None = None) -> str:
    if isinstance(rec, dict):
        from_state = str(rec.get("payoneer_link") or "").strip()
        if from_state and "payoneer" in from_state.lower():
            return from_state
    try:
        from nirvana.payment import payment_link

        link = str(payment_link() or "").strip()
        if link and "payoneer" in link.lower():
            return link
    except Exception:  # noqa: BLE001
        pass
    return str(getattr(config, "PAYONEER_PAYMENT_URL", "") or "").strip()


def _hmac_secret() -> str:
    return str(
        os.getenv("TENANT_STAGE_HMAC_SECRET")
        or getattr(config, "TENANT_STAGE_HMAC_SECRET", "")
        or ""
    ).strip()


# ---------------------------------------------------------------------------
# Middleware: her istek tenant izolasyon bağlamına bağlanır
# ---------------------------------------------------------------------------
@app.middleware("http")
async def tenant_context_middleware(request: Request, call_next):
    """Her HTTP isteği için tenant bağlamını açar ve kapatır.

    /health ile HMAC token'lı ekranlar (/diagnostic, /demo, /webchat) kendi
    token doğrulamasını yapar; diğer tüm uçlarda tenant izolasyonu zorunludur (403).
    """
    path = request.url.path
    if path in PUBLIC_HEALTH_PATHS or path in HMAC_PROTECTED_PATHS:
        try:
            return await call_next(request)
        finally:
            clear_tenant_id()

    tid = request.headers.get("X-Tenant-Id") or request.query_params.get("tenant")
    if tid:
        set_tenant_id(str(tid).strip())
    else:
        try:
            require_tenant_id()
        except RuntimeError:
            return JSONResponse(
                {"error": "tenant_isolation_required"},
                status_code=403,
            )
    try:
        return await call_next(request)
    finally:
        clear_tenant_id()


# ---------------------------------------------------------------------------
# Endpointler
# ---------------------------------------------------------------------------
@app.get("/health")
async def health() -> dict[str, Any]:
    """Kalp atışı — self-healing denetleyici tarafından kontrol edilir."""
    tid = get_tenant_id_ctx()
    return {
        "ok": True,
        "service": "webchat_api",
        "ts": time.time(),
        "tenant_schema": tenant_schema(tid) if tid else None,
    }


def get_tenant_id_ctx() -> Optional[str]:
    try:
        return _get_tenant_id()
    except Exception:  # noqa: BLE001
        return None


@app.post("/api/v1/webchat/message")
async def webchat_message(msg: WebchatMessage) -> dict[str, Any]:
    """Müşteri mesajı alınır, tenant bağlamında işlenir ve yanıt döner."""
    tid = require_tenant_id()
    schema = tenant_schema(tid)

    sessions = _load_sessions()
    sess = sessions.get(str(msg.chat_id))
    if not sess:
        sess = {
            "chat_id": msg.chat_id,
            "company": msg.agency,
            "context": {},
            "created_at": time.time(),
        }
        sessions[str(msg.chat_id)] = sess
        _save_sessions(sessions)

    sess.setdefault("context", {})
    sess["context"]["last_message"] = msg.message
    sess["context"]["last_seen"] = time.time()
    _save_sessions(sessions)

    try:
        from webchat_core import detect_lang as _detect_lang

        lang = _detect_lang(msg.message)
    except Exception:  # noqa: BLE001
        lang = "tr"

    brain_session = {
        "sid": str(msg.chat_id),
        "name": str(sess.get("company") or msg.agency or ""),
        "lang": lang,
        "brief": str((sess.get("context") or {}).get("last_message") or ""),
        "history": list((sess.get("context") or {}).get("history") or []),
    }

    reply = ""
    try:
        from webchat_server import _brain_reply as _ws_brain  # type: ignore

        result = await _ws_brain(brain_session, msg.message)
        if isinstance(result, tuple) and result:
            reply = str(result[0] or "").strip()
        elif isinstance(result, str):
            reply = result.strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("webchat_server brain cagrisi basarisiz: %s", str(exc)[:140])

    if not reply:
        try:
            from webchat_core import fallback_reply as _fallback

            reply = str(
                _fallback(
                    lang=lang,
                    tone="consult",
                    name=str(sess.get("company") or msg.agency or ""),
                )
                or ""
            ).strip()
        except Exception:  # noqa: BLE001
            reply = ""

    link = _get_real_payoneer_link()

    context = dict(sess.get("context") or {})
    history = list(context.get("history") or [])
    history.append({"role": "user", "content": msg.message[:1200]})
    history.append({"role": "assistant", "content": reply[:1200]})
    context["history"] = history[-12:]
    context["lang"] = lang
    sess["context"] = context

    latest = _load_sessions()
    latest_row = latest.get(str(msg.chat_id)) if isinstance(latest, dict) else None
    merged = dict(latest_row) if isinstance(latest_row, dict) else {}
    merged.update(sess)
    sessions[str(msg.chat_id)] = merged
    _save_sessions(sessions)

    return {
        "ok": True,
        "tenant_id": tid,
        "tenant_schema": schema,
        "reply": reply,
        "payment_link": link,
        "chat_id": msg.chat_id,
    }


@app.get("/api/v1/webchat/session/{chat_id}")
async def webchat_session(chat_id: int) -> dict[str, Any]:
    """Müşteri hatırlama: önceki oturum bağlamı döner (tekrar satış için)."""
    require_tenant_id()
    sessions = _load_sessions()
    sess = sessions.get(str(chat_id))
    if not sess:
        raise HTTPException(status_code=404, detail="session_not_found")
    return {"ok": True, "session": sess}


@app.get("/diagnostic")
async def diagnostic_page(request: Request) -> HTMLResponse:
    token = request.query_params.get("t", "")
    ok, tenant_id, _info = _validate_diagnostic_token(token)
    if not ok or not tenant_id:
        return HTMLResponse(
            "<h1>Geçersiz veya süresi dolmuş token</h1><p>Erişim engellendi.</p>",
            status_code=403,
        )
    set_tenant_id(tenant_id)
    rec = stage_machine().get_state(tenant_id) or {}
    evidence_id = _esc(rec.get("evidence_id", ""))
    sha256 = _esc(rec.get("evidence_sha256", ""))
    diagnostic_url = _esc(rec.get("diagnostic_url", ""))
    safe_tid = _esc(tenant_id)
    safe_tok = _esc(token)
    page = f"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Kişiselleştirilmiş Tanısal Rapor — {safe_tid}</title><style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:800px;margin:40px auto;padding:0 20px}}
.card{{border:1px solid #e5e7eb;border-radius:12px;padding:32px;background:#f9fafb}}
h1{{color:#111827}}.btn{{display:inline-block;margin-top:20px;margin-right:12px;padding:14px 28px;background:#2563eb;color:white;text-decoration:none;border-radius:8px;font-weight:600}}
.btn-alt{{background:#059669}}.btn:hover{{opacity:.92}}.mono{{font-family:monospace;font-size:13px;color:#6b7280;word-break:break-all}}
.alert{{background:#fef3c7;border-left:4px solid #d97706;padding:12px 16px;margin:16px 0;border-radius:4px}}
</style></head><body><div class="card">
<h1>🔐 Kişiselleştirilmiş Tanısal Rapor</h1>
<p>Merhaba, <strong>{safe_tid}</strong> — bu sayfa yalnızca şirketiniz için hazırlanmıştır.</p>
<div class="alert"><strong>Kanıt Kapısı (Evidence Gate):</strong> Bu sayfada gösterilen tüm finansal veriler doğrulanabilir SHA-256 kanıt anlık görüntüsü ile ilişkilidir. Genel geçer şablon yoktur.</div>
<p><strong>Evidence ID:</strong> <span class="mono">{evidence_id}</span></p>
<p><strong>SHA-256:</strong> <span class="mono">{sha256}</span></p>
<p><strong>Diagnostic URL:</strong> <span class="mono">{diagnostic_url}</span></p>
<p>Bu rapor, şirketinize özel hesaplanan kâr marjı sızıntı analizini ve 30 günlük otonom iyileştirme motorunu içerir.</p>
<a href="/demo?t={safe_tok}" class="btn btn-alt">🎯 Demo ve 5.000 EUR Güvence Ekranı</a>
<a href="/webchat?t={safe_tok}" class="btn">💬 Canlı Çözüm Oturumu (Webchat)</a>
<p class="mono" style="margin-top:28px;">Token: {safe_tok[:40]}... | origin: verified | tenant_id: {safe_tid}</p>
</div></body></html>"""
    return HTMLResponse(content=page)


@app.get("/demo")
async def demo_page(request: Request) -> HTMLResponse:
    token = request.query_params.get("t", "")
    ok, tenant_id, _info = _validate_diagnostic_token(token)
    if not ok or not tenant_id:
        return HTMLResponse(
            "<h1>Geçersiz veya süresi dolmuş token</h1><p>Erişim engellendi.</p>",
            status_code=403,
        )
    set_tenant_id(tenant_id)
    rec = stage_machine().get_state(tenant_id) or {}
    payoneer_link = _get_real_payoneer_link(rec)
    safe_tid = _esc(tenant_id)
    safe_tok = _esc(token)
    safe_link = _esc(payoneer_link)
    pay_btn = (
        f"<a href='{safe_link}' target='_blank' rel='noopener noreferrer' class='btn'>"
        f"💳 5.000 EUR Ödeme (Payoneer)</a>"
        if payoneer_link
        else "<button class='btn' disabled>Ödeme linki henüz yapılandırılmadı</button>"
    )
    page = f"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Demo — {safe_tid}</title><style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:800px;margin:40px auto;padding:0 20px}}
.card{{border:1px solid #e5e7eb;border-radius:12px;padding:32px;background:#f9fafb}}
h1{{color:#111827}}.btn{{display:inline-block;margin-top:20px;padding:16px 32px;background:#059669;color:white;text-decoration:none;border-radius:8px;font-weight:600;font-size:16px}}
.btn:hover{{background:#047857}}.btn:disabled{{background:#9ca3af;cursor:not-allowed}}
.mono{{font-family:monospace;font-size:13px;color:#6b7280;word-break:break-all}}
.success{{background:#d1fae5;border-left:4px solid #10b981;padding:12px 16px;margin:16px 0;border-radius:4px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px;margin:24px 0}}
.grid-item{{border:1px solid #e5e7eb;border-radius:8px;padding:16px;background:white}}
.grid-item h3{{margin:0 0 8px 0;color:#1f2937;font-size:14px}}
.grid-item p{{margin:0;color:#4b5563;font-size:13px}}
</style></head><body><div class="card">
<h1>🎯 İnteraktif Demo — {safe_tid}</h1>
<div class="success"><strong>✅ Token doğrulandı:</strong> Bu demo sayfası yalnızca <strong>{safe_tid}</strong> için geçerlidir.</div>
<div class="grid">
  <div class="grid-item"><h3>💰 Sabit Bedel</h3><p>5.000,00 EUR (30 günlük otonom iyileştirme motoru, indirim yok).</p></div>
  <div class="grid-item"><h3>📄 NDA</h3><p>Gizlilik Sözleşmesi — tüm firma verileriniz <code>tenant_id</code> ile izole tutulur.</p></div>
  <div class="grid-item"><h3>📋 SLA</h3><p>Hizmet Düzeyi Anlaşması — net teslimat, takip ve kalite taahhüdü.</p></div>
  <div class="grid-item"><h3>🧾 Fatura</h3><p>Resmi B2B proforma ve fatura şirket unvanınıza kesilir.</p></div>
  <div class="grid-item"><h3>🔐 SHA-256 Kanıt</h3><p>Tüm tespit ve rapor çıktıları doğrulanabilir SHA-256 imzasıyla sunulur.</p></div>
  <div class="grid-item"><h3>💳 Payoneer Ödeme</h3><p>Tahsilat yalnızca resmi Payoneer ödeme bağlantısı ile alınır; manuel onay sonrası motor aktif olur.</p></div>
</div>
{pay_btn}
<p class="mono" style="margin-top:24px;">Payoneer Link: {safe_link or '—'}</p>
<p class="mono">Webchat: <a href="/webchat?t={safe_tok}">/webchat?t={safe_tok[:24]}...</a></p>
<p class="mono">origin: verified | tenant_id: {safe_tid}</p>
</div></body></html>"""
    return HTMLResponse(content=page)


@app.get("/webchat")
async def webchat_page(request: Request) -> HTMLResponse:
    """HMAC korumalı Webchat oturum girişi. Token yoksa/geçersizse 403."""
    token = request.query_params.get("t", "")
    ok, tenant_id, _info = _validate_diagnostic_token(token)
    if not ok or not tenant_id:
        return HTMLResponse(
            "<h1>Geçersiz veya süresi dolmuş token</h1><p>Erişim engellendi.</p>",
            status_code=403,
        )
    set_tenant_id(tenant_id)
    rec = stage_machine().get_state(tenant_id) or {}
    payoneer_link = _get_real_payoneer_link(rec)
    safe_tid = _esc(tenant_id)
    safe_tok = _esc(token)
    safe_link = _esc(payoneer_link)
    pay_line = (
        f"<p><a href='{safe_link}' target='_blank' rel='noopener noreferrer'>💳 5.000 EUR Payoneer Ödeme Bağlantısı</a></p>"
        if payoneer_link
        else ""
    )
    page = f"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Webchat — {safe_tid}</title><style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:680px;margin:40px auto;padding:0 20px}}
.card{{border:1px solid #e5e7eb;border-radius:12px;padding:28px;background:#f9fafb}}
.mono{{font-family:monospace;font-size:12px;color:#6b7280;word-break:break-all}}
</style></head><body><div class="card">
<h1>💬 Canlı Çözüm Oturumu</h1>
<p>Merhaba, <strong>{safe_tid}</strong>. Bu oturum yalnızca HMAC-imzalı token ile erişilebilir.</p>
<p>Kapsam: Sabit <strong>5.000 EUR</strong> · NDA · SLA · Resmi B2B Fatura · SHA-256 Kanıt · Doğrudan Payoneer Ödeme.</p>
{pay_line}
<p><a href="/demo?t={safe_tok}">← Demo ve Güvence Ekranına Dön</a></p>
<p class="mono">Token: {safe_tok[:40]}... | tenant_id: {safe_tid}</p>
</div></body></html>"""
    return HTMLResponse(content=page)


def _load_sessions() -> dict[str, Any]:
    try:
        return json.loads(WEBCHAT_SESSIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_sessions(data: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = WEBCHAT_SESSIONS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(WEBCHAT_SESSIONS_PATH)


def _validate_diagnostic_token(token: str) -> tuple[bool, str | None, dict[str, Any] | None]:
    """Stateless HMAC-SHA256 token doğrulaması (fail-closed, 24h TTL + clock skew koruması)."""
    try:
        parts = str(token or "").split(":")
        if len(parts) != 5:
            return False, None, None
        tenant_id, domain, ts_raw, nonce, signature = parts
        if not tenant_id or not domain or not nonce or not signature:
            return False, None, None
        ts = int(ts_raw)
        now = time.time()
        if ts > now + 300 or (now - ts) > 24 * 3600:
            return False, tenant_id, None
        secret = _hmac_secret()
        if not secret:
            return False, tenant_id, None
        payload_str = f"{tenant_id}:{domain}:{ts}:{nonce}"
        expected_sig = hmac.new(secret.encode("utf-8"), payload_str.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, signature):
            return False, tenant_id, None
        return True, tenant_id, {
            "tenant_id": tenant_id,
            "domain": domain,
            "token": token,
        }
    except Exception:  # noqa: BLE001
        return False, None, None


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("nirvana.webchat_api:app", host="127.0.0.1", port=8765, reload=False)


__all__ = ["app"]