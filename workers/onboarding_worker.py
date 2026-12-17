"""Async onboarding worker (target: workers/onboarding_worker.py).

Thin adapter over nirvana.onboarding_agent: odemesi ve sozlesmesi dogrulanmis
(telegram_sessions.fulfillment_ready) sohbetlere karsilama protokolunu
(sozlesme paketi + erisim kilavuzu) teslim eder ve ilk teslimat isini
nirvana.delivery_worker hattina baglar.

Odeme kapisi korunur: fulfillment_ready olmayan sohbete hicbir sey gitmez.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

LOG_NAME = "onboarding_worker_log.json"
DELIVERY_SERVICE = "infra-sweep"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sessions() -> dict[str, Any]:
    """telegram_sessions disk kaydi (chat_id -> row); okunamazsa bos."""
    try:
        import telegram_sessions as ts
        loader = getattr(ts, "_load", None)
        data = loader() if callable(loader) else {}
        return dict(data or {}) if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram_sessions okunamadi: %s", exc)
        return {}


def pending_chats() -> list[int]:
    """fulfillment_ready olan ve henuz onboarding gonderilmemis sohbetler."""
    try:
        import telegram_sessions as ts
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram_sessions import edilemedi: %s", exc)
        return []
    out: list[int] = []
    for key, row in _sessions().items():
        if not isinstance(row, dict) or row.get("onboarded"):
            continue
        try:
            chat_id = int(row.get("chat_id") or key)
        except (TypeError, ValueError):
            continue
        try:
            if ts.fulfillment_ready(chat_id):
                out.append(chat_id)
        except Exception:  # noqa: BLE001 — bozuk satir digerlerini engellemez
            continue
    return sorted(out)


def verify(packet: str) -> bool:
    """Onboarding protokolu gercekten uretildi mi? (bos/sablon paket gitmez)"""
    text = str(packet or "").strip()
    if not text:
        return False
    welcome = ("Erişim kılavuzu" in text) or ("Access guide" in text)
    terms = ("Sözleşme paketi" in text) or ("retainer" in text.lower())
    return bool(welcome and terms)


def _log(row: dict[str, Any]) -> None:
    try:
        from nirvana.registry import state_path
        path = state_path(LOG_NAME)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = []
        data = data if isinstance(data, list) else []
        data.append(row)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data[-200:], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.warning("onboarding log yazilamadi", exc_info=True)


def _ensure_delivery_job(chat_id: int) -> dict[str, Any]:
    """Karsilama sonrasi ilk teslimat isini delivery_worker kuyruguna baglar."""
    try:
        import telegram_sessions as ts
        from nirvana import delivery_worker as dw
        from nirvana.forget_guard import domain_of
        row = ts._row(chat_id)
        domain = domain_of(str(row.get("host") or row.get("target_domain")
                               or row.get("company") or ""))
        if not domain:
            return {"ok": False, "reason": "no_domain"}
        return dict(dw.start_job(int(chat_id), domain, DELIVERY_SERVICE) or {})
    except Exception as exc:  # noqa: BLE001 — is acma hatasi karsilamayi durdurmaz
        logger.warning("delivery job acilamadi (%s): %s", chat_id, exc)
        return {"ok": False, "reason": str(exc)[:120]}


def dispatch_welcome(chat_id: int, *, notify: bool = True, turkish: bool | None = None) -> dict[str, Any]:
    """Tek sohbete karsilama protokolunu teslim et (kapi: onboarding_agent)."""
    chat_id = int(chat_id)
    if turkish is None:
        try:
            import telegram_sessions as ts
            turkish = bool(ts._row(chat_id).get("turkish", True))
        except Exception:
            turkish = True
    try:
        from nirvana.onboarding_agent import packet_for
        packet = packet_for(chat_id, turkish=bool(turkish))
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding paketi uretilemedi (%s): %s", chat_id, exc)
        packet = ""
    if not packet:
        return {"ok": False, "chat_id": chat_id, "sent": False, "reason": "gate_closed_or_empty"}
    if not verify(packet):
        logger.warning("onboarding paketi dogrulanmadi (%s)", chat_id)
        return {"ok": False, "chat_id": chat_id, "sent": False, "reason": "packet_unverified"}
    sent = False
    if notify:
        try:
            from nirvana import delivery_worker as dw
            sent = bool(dw.send_customer_message(chat_id, packet))
        except Exception as exc:  # noqa: BLE001
            logger.warning("onboarding gonderimi basarisiz (%s): %s", chat_id, exc)
    try:
        import telegram_sessions as ts
        ts._put(chat_id, onboarded=bool(sent), onboarding_sent=bool(sent), onboarding_at=_now())
    except Exception:  # noqa: BLE001
        logger.warning("onboarding isareti yazilamadi (%s)", chat_id)
    job = _ensure_delivery_job(chat_id)
    entry = {"chat_id": chat_id, "sent": bool(sent), "notified": bool(notify),
             "at": _now(), "delivery_job": job}
    _log(entry)
    return {"ok": bool(sent or not notify), "packet": packet, **entry}


def status() -> dict[str, Any]:
    """Kuyruk ozeti: bekleyen karsilama + toplam kayit."""
    pending = pending_chats()
    try:
        from nirvana.registry import state_path
        rows = json.loads(state_path(LOG_NAME).read_text(encoding="utf-8"))
        logged = len(rows) if isinstance(rows, list) else 0
    except (OSError, ValueError):
        logged = 0
    return {"pending": len(pending), "pending_chats": pending, "logged": logged}


def run_batch(limit: int = 5, notify: bool = True, chat_id: int | None = None,
              run_delivery: bool = False) -> dict[str, Any]:
    """Kuyruktaki (veya verilen) fulfillment_ready sohbetlere karsilama teslim eder."""
    if chat_id is not None:
        targets = [int(chat_id)]
    else:
        targets = pending_chats()[:max(1, int(limit))]
    results = [dispatch_welcome(cid, notify=notify) for cid in targets]
    delivered = sum(1 for r in results if r.get("sent"))
    pipeline: dict[str, Any] = {}
    if run_delivery:
        try:
            from workers import delivery_pipeline as dp
            pipeline = dp.run_batch(limit=min(2, max(1, int(limit))), notify=notify)
        except Exception as exc:  # noqa: BLE001
            logger.warning("delivery_pipeline cagrisi atlandi: %s", exc)
            pipeline = {"error": str(exc)[:140]}
    out: dict[str, Any] = {"pending": len(targets), "delivered": delivered, "items": results}
    if run_delivery:
        out["delivery_pipeline"] = pipeline
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(run_batch(run_delivery=True), ensure_ascii=False, indent=2, default=str))