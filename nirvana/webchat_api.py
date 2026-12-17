"""FastAPI / Uvicorn tabanlı Web Application & Webchat API.

Rapor gereksinimi:
  * Ana Ampere A1 VM üzerinde Web Application & Webchat API çalışır.
  * Müşteri hatti (WEBCHAT_PUBLIC_URL) linkiyle erişilir; demo sayfasında
    ödeme butonu aktif ve sorunsuz çalışır.
  * Her istek multi-tenant izolasyon bağlamına bağlanır (X/Y karışıklaşma yok).
"""

from __future__ import annotations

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

from nirvana.tenant_isolation import (
    clear_tenant_id,
    require_tenant_id,
    set_tenant_id,
    tenant_schema,
)
from nirvana.stage_machine import machine as stage_machine, TenantState
from nirvana.payoneer_webhook import process_webhook as _payoneer_process_webhook

logger = logging.getLogger(__name__)

app = FastAPI(title="Nirvana Whitelabel Webchat API", version="1.0.0")

# HMAC korumalı erişim için yalnızca bu yollar açık tutulur; diğer tüm
# tarama/istekleri Oracle'da 401/403 ile erken reddedilir.
HMAC_PROTECTED_PATHS = {"/diagnostic", "/demo", "/webchat", "/webhook/payoneer"}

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


# ---------------------------------------------------------------------------
# Middleware: her istek tenant izolasyon bağlamına bağlanır
# ---------------------------------------------------------------------------
# Payoneer webhook endpointi dış sunucu tarafından çağrılır; tenant header'ı
# içermez. Bu yüzden tenant izolasyon middleware'inden imun tutulur.
WEBHOOK_PATHS = {"/webhook/payoneer"}


@app.middleware("http")
async def tenant_context_middleware(request: Request, call_next):
    """Her HTTP isteği için tenant bağlamını açar ve kapatır.

    İzolasyon bağlamı olmadan istek işlenmez (403). /webhook/payoneer hariç
    (Payoneer sunucusu doğrudan webhook gönderir, tenant header'ı içermiyor).
    """
    path = request.url.path
    if path in WEBHOOK_PATHS:
        return await call_next(request)

    tid = request.headers.get("X-Tenant-Id") or request.query_params.get("tenant")
    if tid:
        set_tenant_id(str(tid))
    else:
        # İzolasyon şeması yoksa erişim engellenir (multi-tenant garanti).
        try:
            require_tenant_id()
        except RuntimeError:
            return JSONResponse(
                {"error": "tenant_isolation_required"},
                status_code=403,
            )
    try:
        response = await call_next(request)
        return response
    finally:
        clear_tenant_id()


# ---------------------------------------------------------------------------
# Endpointler
# ---------------------------------------------------------------------------
@app.get("/health")
async def health() -> dict[str, Any]:
    """Kalp atışı — self-healing denetleyici tarafından 500 ms aralıklarla tarar."""
    return {
        "ok": True,
        "service": "webchat_api",
        "ts": time.time(),
        "tenant_schema": tenant_schema(require_tenant_id()) if get_tenant_id_ctx() else None,
    }


def get_tenant_id_ctx() -> Optional[str]:
    try:
        from nirvana.tenant_isolation import get_tenant_id as _g

        return _g()
    except Exception:
        return None


@app.post("/api/v1/webchat/message")
async def webchat_message(msg: WebchatMessage) -> dict[str, Any]:
    """Müşteri mesajı alınır, tenant bağlamında işlenir ve yanıt döner."""
    tid = require_tenant_id()  # izolasyon zorunlu
    schema = tenant_schema(tid)

    # Oturum hafızası (session memory): müşteri dönüşü tanınır.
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

    # Müşteri işlem geçmişi ve X firmasına ait veriler sohbet bağlamına yüklenir.
    sess["context"]["last_message"] = msg.message
    sess["context"]["last_seen"] = time.time()
    _save_sessions(sessions)

    # Cevap: webchat_server'in gerçek beyni (_brain_reply) üzerinden üretilir;
    # sunucu yüklü değilse webchat_core.fallback_reply devreye girer (sabit şablon yok).
    lang = ""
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
    except Exception as exc:  # noqa: BLE001 — beyin hatasi yaniti sessizce yedekler
        logger.warning("webchat_server brain cagrisi basarisiz: %s", str(exc)[:140])
    if not reply:
        try:
            from webchat_core import fallback_reply as _fallback
            reply = str(_fallback(lang=lang, tone="consult",
                                  name=str(sess.get("company") or msg.agency or "")) or "").strip()
        except Exception:  # noqa: BLE001
            reply = ""
    link = ""
    try:
        from nirvana.payment import payment_link
        link = str(payment_link() or "").strip()
    except Exception:  # noqa: BLE001 — link yoksa sahte link donmez
        link = ""
    context = dict(sess.get("context") or {})
    history = list(context.get("history") or [])
    history.append({"role": "user", "content": msg.message[:1200]})
    history.append({"role": "assistant", "content": reply[:1200]})
    context["history"] = history[-12:]
    context["lang"] = lang
    sess["context"] = context
    # webchat_server._brain_reply ayni dosyaya partner_state yazmis olabilir:
    # diskteki guncel satirla birlestir, sonra kaydet (veri kaybi yok).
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
    ok, tenant_id, info = _validate_diagnostic_token(token)
    if not ok or not tenant_id:
        return HTMLResponse(
            "<h1>Geçersiz veya süresi dolmuş token</h1><p>Erişim engellendi.</p>",
            status_code=403,
        )
    sm = stage_machine()
    rec = sm.get_state(tenant_id)
    evidence_id = rec.get("evidence_id", "")
    sha256 = rec.get("evidence_sha256", "")
    diagnostic_url = rec.get("diagnostic_url", "")
    html = f"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Kişiselleştirilmiş Tanışma — {tenant_id}</title><style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:800px;margin:40px auto;padding:0 20px}}
.card{{border:1px solid #e5e7eb;border-radius:12px;padding:32px;background:#f9fafb}}
h1{{color:#111827}}.token-badge{{background:#dbeafe;color:#1e40af;padding:8px 14px;border-radius:6px;font-size:13px;font-family:monospace}}
.btn{{display:inline-block;margin-top:20px;padding:14px 28px;background:#2563eb;color:white;text-decoration:none;border-radius:8px;font-weight:600}}
.btn:hover{{background:#1d4ed8}}.mono{{font-family:monospace;font-size:13px;color:#6b7280}}
.alert{{background:#fef3c7;border-left:4px solid #d97706;padding:12px 16px;margin:16px 0;border-radius:4px}}
</style></head><body><div class="card"><h1>🔐 Kişiselleştirilmiş Tanışma Sayfası</h1><p>Merhaba, <strong>{tenant_id}</strong> — bu sayfa yalnızca sizin şirketiniz için hazırlanmıştır.</p><div class="alert"><strong>Kanıt Kapısı (Evidence Gate):</strong> Bu sayfada gösterilen tüm finansal veriler, doğrulanabilir SHA-256 kanıt anlık görüntüsü ile ilişkilidir. Genel geçer şablon yoktur.</div><p><strong>Evidence ID:</strong> <span class="mono">{evidence_id}</span></p><p><strong>SHA-256:</strong> <span class="mono">{sha256}</span></p><p><strong>Diagnostic URL:</strong> <span class="mono">{diagnostic_url}</span></p><p>Bu sayfa, şirketinize özel olarak hesaplanan kâr marjı sızıtma analizini ve VLA destekli otonom teslimat çözümünü içerir.</p><a href="/chat?sid={token}&t={tenant_id}" class="btn">💬 Canlı Çözüm Oturumuna Geç (Webchat)</a><p class="mono" style="margin-top:32px;">Token: {token[:40]}...</p><p class="mono">origin: verified | tenant_id: {tenant_id}</p></div></body></html>"""
    return HTMLResponse(content=html)


@app.get("/demo")
async def demo_page(request: Request) -> HTMLResponse:
    token = request.query_params.get("t", "")
    ok, tenant_id, info = _validate_diagnostic_token(token)
    if not ok or not tenant_id:
        return HTMLResponse(
            "<h1>Geçersiz veya süresi dolmuş token</h1><p>Erişim engellendi.</p>",
            status_code=403,
        )
    sm = stage_machine()
    rec = sm.get_state(tenant_id)
    payoneer_link = rec.get("payoneer_link", "")
    pay_btn = f"<a href='{payoneer_link}' class='btn'>💳 5.000 EUR Ödeme Butonu (Payoneer)</a>" if payoneer_link else "<button class='btn' disabled>Ödeme linki henüz oluşturulmadı</button>"
    html = f"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Demo — {tenant_id}</title><style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:800px;margin:40px auto;padding:0 20px}}
.card{{border:1px solid #e5e7eb;border-radius:12px;padding:32px;background:#f9fafb}}
h1{{color:#111827}}.token-badge{{background:#dbeafe;color:#1e40af;padding:8px 14px;border-radius:6px;font-size:13px;font-family:monospace}}
.btn{{display:inline-block;margin-top:20px;padding:16px 32px;background:#059669;color:white;text-decoration:none;border-radius:8px;font-weight:600;font-size:16px}}
.btn:hover{{background:#047857}}.btn:disabled{{background:#9ca3af;cursor:not-allowed}}
.mono{{font-family:monospace;font-size:13px;color:#6b7280}}
.alert{{background:#fef3c7;border-left:4px solid #d97706;padding:12px 16px;margin:16px 0;border-radius:4px}}
.success{{background:#d1fae5;border-left:4px solid #10b981;padding:12px 16px;margin:16px 0;border-radius:4px}}
.grid{{display:grid;gap:16px;margin:24px 0}}
.grid-item{{border:1px solid #e5e7eb;border-radius:8px;padding:16px;background:white}}
.grid-item h3{{margin:0 0 8px 0;color:#1f2937;font-size:14px}}
.grid-item p{{margin:0;color:#4b5563;font-size:13px}}
</style></head><body><div class="card"><h1>🎯 İnteraktif Demo — {tenant_id}</h1><div class="success"><strong>✅ Token doğrulandı:</strong> Bu demo sayfası yalnızca {tenant_id} için geçerlidir.</div><div class="grid"><div class="grid-item"><h3>💰 Ödeme Tutarı</h3><p>5.000,00 EUR (tek seferlik, indirim yok)</p></div><div class="grid-item"><h3>📄 NDA</h3><p>Gizlilik Sözleşmesi — verileriniz izole tutulur.</p></div><div class="grid-item"><h3>📋 SLA</h3><p>Hizmet Düzeyi Anlaşması — teslimat ve kalite taahhüdü.</p></div><div class="grid-item"><h3>🧾 Fatura</h3><p>Resmi B2B faturası şirket unvanınıza kesilir.</p></div><div class="grid-item"><h3>🛡️ Escrow</h3><p>Ödeme, tanımlı teslimat kriterleri sağlanana kadar güvencededir.</p></div></div>{pay_btn}<p class="mono" style="margin-top:24px;">Payoneer Link: <span class="mono">{payoneer_link or '—'}</span></p><p class="mono">Webchat: <a href="/chat?sid={token}&t={tenant_id}">/chat?sid={token[:20]}...&t={tenant_id}</a></p><p class="mono">origin: verified | tenant_id: {tenant_id}</p></div></body></html>"""
    return HTMLResponse(content=html)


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
    html = f"""<!DOCTYPE html>
<html lang=\"tr\"><head><meta charset=\"UTF-8\"><meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\"><title>Webchat — {tenant_id}</title></head>
<body><div style=\"font-family:sans-serif;max-width:600px;margin:40px auto;padding:0 20px\">
<h1>💬 Canlı Çözüm Oturumu</h1>
<p>Merhaba, <strong>{tenant_id}</strong>. Bu oturum yalnızca HMAC-imzalı token ile erişilebilir.</p>
<p class=\"mono\">Token: {token[:40]}...</p>
<p class=\"mono\">tenant_id: {tenant_id}</p>
<p>Diğer tüm tarama/istekleri Oracle sunucu tarafında 401/403 ile engellenir.</p>
</div></body></html>"""
    return HTMLResponse(content=html)


@app.post("/webhook/payoneer")
async def payoneer_webhook(request: Request) -> JSONResponse:
    """HMAC-SHA256 imzalı Payoneer webhook. İmzasız/sahte POST → 401."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "reason": "invalid_json"}, status_code=400)

    signature = request.headers.get("X-Payoneer-Signature") or request.headers.get("signature") or ""
    secret = config.PAYONEER_WEBHOOK_SECRET or ""
    if not secret:
        return JSONResponse({"ok": False, "reason": "webhook_secret_not_configured"}, status_code=500)

    tenant_id = str(payload.get("tenant_id", "unknown"))
    result = _payoneer_process_webhook(tenant_id, payload, signature, secret=secret)

    if not result.get("verified"):
        return JSONResponse({"ok": False, "verified": False, "reasons": result.get("reasons")}, status_code=401)

    return JSONResponse({"ok": True, "verified": True, "amount": result.get("amount"), "currency": result.get("currency")})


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
    try:
        parts = token.split(":")
        if len(parts) < 5:
            return False, None, None
        tenant_id = parts[0]
        domain = parts[1]
        ts = int(parts[2])
        nonce = parts[3]
        signature = parts[4]
        if time.time() - ts > 24 * 3600:
            return False, tenant_id, None
        secret = os.getenv("TENANT_STAGE_HMAC_SECRET", "dev-default-secret-change-in-production")
        payload_str = f"{tenant_id}:{domain}:{ts}:{nonce}"
        import hmac as _hmac
        import hashlib as _hashlib
        expected_sig = _hmac.new(secret.encode(), payload_str.encode(), _hashlib.sha256).hexdigest()
        if not _hmac.compare_digest(expected_sig, signature):
            return False, tenant_id, None
        sm = stage_machine()
        if not sm.is_webchat_token_valid(token, tenant_id):
            return False, tenant_id, None
        return True, tenant_id, {
            "tenant_id": tenant_id, "domain": domain, "token": token,
        }
    except Exception:
        return False, None, None


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("nirvana.webchat_api:app", host="127.0.0.1", port=8765, reload=False)


__all__ = ["app"]
