"""Minimal authenticated ingest API for GitHub payload_optimizer pushes.

Binds to loopback by default; GitHub Actions reaches it via SSH curl so the
Oracle HTTP probe budget is never spent on discovery fetches.
"""

from __future__ import annotations

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import config
import optimized_ingest

logger = logging.getLogger(__name__)


def handle_payment_approval(payload: dict[str, Any]) -> dict[str, Any]:
    """Patron onaylı ödeme kaydı (WEBHOOK YOK): /onayla sonrası anında tedarik.

    Token ile korunur; Telegram /onayla sonrası çağrılır, webhook dinlenmez.
    """
    chat_raw = str(payload.get("chat_id") or "").strip()
    if not chat_raw.isdigit():
        return {"ok": False, "error": "missing_chat_id"}
    chat_id = int(chat_raw)
    amount = str(payload.get("amount") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper() or "EUR"
    from nirvana.payment import PAYMENT_AMOUNT, PAYMENT_CURRENCY
    if PAYMENT_CURRENCY not in currency or int(float(amount or 0)) != int(PAYMENT_AMOUNT):
        import owner_notify
        owner_notify.send(
            f"⚠️ ÖDEME TUTAR UYARISI — chat {chat_id}: {amount} {currency} geldi; "
            f"beklenen {PAYMENT_AMOUNT} {PAYMENT_CURRENCY}. Tedarik başlatılmadı.")
        return {"ok": False, "error": "amount_mismatch"}
    import telegram_sessions
    row = telegram_sessions._row(chat_id) or {}
    telegram_sessions.mark_payment(chat_id)
    telegram_sessions._put(chat_id, terms_acknowledged=True, webhook_verified=True)
    who = str(row.get("company") or "—")
    # ANINDA TEDARİK: portal + API anahtari + ilk teslimat isi + kontenjan kapatma.
    provision_report: dict[str, Any] = {}
    try:
        from core import whitelabel_provision as _prov  # type: ignore
        provision_report = _prov.provision_paid_chat(chat_id, amount=amount, currency=currency) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Instant provisioning atlandi (chat %s): %s", chat_id, exc)
        provision_report = {"ok": False, "reason": "provision_error"}
    return {"ok": True, "chat_id": chat_id, "company": who, "provision": provision_report}


def _token_ok(header_value: str | None) -> bool:
    expected = str(getattr(config, "INGEST_API_TOKEN", "") or os.getenv("INGEST_API_TOKEN", "")).strip()
    if not expected:
        return False
    raw = (header_value or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw == expected


class IngestHandler(BaseHTTPRequestHandler):
    server_version = "devsolve-ingest/1"

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/health":
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        route = self.path.rstrip("/")
        if route == "/api/v1/payment-approval":
            self._payment_approval()
            return
        if route == "/api/v1/ingest/results":
            self._ingest_results()
            return
        if route != "/api/v1/ingest":
            self._json(404, {"error": "not_found"})
            return
        if not _token_ok(self.headers.get("Authorization")):
            self._json(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 5_000_000:
            self._json(400, {"error": "invalid_body_size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "invalid_payload"})
            return
        try:
            stats = optimized_ingest.ingest_batch(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Ingest failed")
            self._json(500, {"error": "ingest_failed", "detail": str(exc)[:200]})
            return
        self._json(200, {"ok": True, **stats})

    def _payment_approval(self) -> None:
        """Token ile korunan patron onaylı ödeme kaydı (webhook YOK)."""
        if not _token_ok(self.headers.get("Authorization")):
            self._json(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 100_000:
            self._json(400, {"error": "invalid_body_size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "invalid_payload"})
            return
        try:
            result = handle_payment_approval(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Payment approval handling failed")
            self._json(500, {"error": "approval_failed", "detail": str(exc)[:200]})
            return
        self._json(200, result)

    def _ingest_results(self) -> None:
        """GitHub form-worker'dan gelen SUBMITTED lead sonuçlarını Oracle'a yaz."""
        if not _token_ok(self.headers.get("Authorization")):
            self._json(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 5_000_000:
            self._json(400, {"error": "invalid_body_size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "invalid_payload"})
            return
        try:
            stats = optimized_ingest.ingest_results(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Ingest results failed")
            self._json(500, {"error": "ingest_failed", "detail": str(exc)[:200]})
            return
        self._json(200, {"ok": True, **stats})


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host = str(getattr(config, "INGEST_BIND_HOST", "127.0.0.1") or "127.0.0.1")
    port = int(getattr(config, "INGEST_API_PORT", 8787) or 8787)
    if not str(getattr(config, "INGEST_API_TOKEN", "") or "").strip():
        logger.error("INGEST_API_TOKEN is not configured")
        return 1
    server = ThreadingHTTPServer((host, port), IngestHandler)
    logger.info("Ingest API listening on http://%s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Ingest API stopped")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
