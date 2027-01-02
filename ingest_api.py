"""Minimal authenticated ingest API for GitHub payload_optimizer and form-worker pushes.

Binds to loopback by default; GitHub Actions reaches it via SSH curl so the
Oracle HTTP probe budget is never spent on discovery fetches.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import config
import optimized_ingest

logger = logging.getLogger(__name__)


def _parse_amount(raw: str) -> float | None:
    text = (raw or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _expected_token() -> str:
    return str(
        getattr(config, "INGEST_API_TOKEN", "") or os.getenv("INGEST_API_TOKEN", "")
    ).strip()


def _token_ok(header_value: str | None) -> bool:
    expected = _expected_token()
    if not expected:
        return False
    raw = (header_value or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw:
        return False
    return hmac.compare_digest(raw, expected)


def handle_payment_approval(payload: dict[str, Any]) -> dict[str, Any]:
    """Patron onaylı ödeme kaydı (WEBHOOK YOK): onay sonrası anında tedarik.

    Token ile korunur; owner onayından sonra çağrılır, webhook dinlenmez.
    """
    chat_raw = str(payload.get("chat_id") or "").strip()
    if not chat_raw.isdigit():
        return {"ok": False, "error": "missing_chat_id"}
    chat_id = int(chat_raw)
    amount = str(payload.get("amount") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper() or "EUR"

    from nirvana.payment import PAYMENT_AMOUNT, PAYMENT_CURRENCY

    parsed_amount = _parse_amount(amount)
    if (
        PAYMENT_CURRENCY not in currency
        or parsed_amount is None
        or int(round(parsed_amount)) != int(PAYMENT_AMOUNT)
    ):
        import owner_notify

        owner_notify.send(
            f"⚠️ ÖDEME TUTAR UYARISI — chat {chat_id}: {amount} {currency} geldi; "
            f"beklenen {PAYMENT_AMOUNT} {PAYMENT_CURRENCY}. Tedarik başlatılmadı."
        )
        return {"ok": False, "error": "amount_mismatch"}

    import telegram_sessions

    row = telegram_sessions._row(chat_id) or {}
    telegram_sessions.mark_payment(chat_id)
    telegram_sessions._put(chat_id, terms_acknowledged=True, owner_verified=True)
    who = str(row.get("company") or "—")

    # ANINDA TEDARİK: portal + API anahtarı + ilk teslimat işi + kontenjan kapatma.
    provision_report: dict[str, Any] = {}
    try:
        from core import whitelabel_provision as _prov  # type: ignore

        provision_report = (
            _prov.provision_paid_chat(chat_id, amount=amount, currency=currency) or {}
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Instant provisioning atlandı (chat %s): %s", chat_id, exc)
        provision_report = {"ok": False, "reason": "provision_error"}
    return {"ok": True, "chat_id": chat_id, "company": who, "provision": provision_report}


class _FastIngestServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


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

    def _route(self) -> str:
        return urlsplit(self.path).path.rstrip("/") or "/"

    def _read_json_body(self, max_bytes: int) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            self._json(400, {"error": "invalid_content_length"})
            return None
        if length <= 0 or length > max_bytes:
            self._json(400, {"error": "invalid_body_size"})
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "invalid_json"})
            return None
        if not isinstance(payload, dict):
            self._json(400, {"error": "invalid_payload"})
            return None
        return payload

    def do_GET(self) -> None:
        if self._route() == "/health":
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        route = self._route()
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
        payload = self._read_json_body(5_000_000)
        if payload is None:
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
        payload = self._read_json_body(100_000)
        if payload is None:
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
        payload = self._read_json_body(5_000_000)
        if payload is None:
            return
        try:
            stats = optimized_ingest.ingest_results(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Ingest results failed")
            self._json(500, {"error": "ingest_failed", "detail": str(exc)[:200]})
            return
        self._json(200, {"ok": True, **stats})


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = str(getattr(config, "INGEST_BIND_HOST", "127.0.0.1") or "127.0.0.1")
    port = int(getattr(config, "INGEST_API_PORT", 8787) or 8787)
    if not _expected_token():
        logger.error("INGEST_API_TOKEN is not configured")
        return 1
    server = _FastIngestServer((host, port), IngestHandler)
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
