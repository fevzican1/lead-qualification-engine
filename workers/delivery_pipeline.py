"""Async delivery worker pipeline (target: workers/delivery_pipeline.py).

Thin adapter over nirvana.delivery_worker: kuyruk -> gorev atama -> cikti
dogrulama. Odeme kapisi korunur; tum agir is mevcut lane'de.
"""
from __future__ import annotations
import logging
from typing import Any
logger = logging.getLogger(__name__)


def queue_depth(kind: str = "delivery") -> dict:
    """Teslimat kuyrugu + task_queue durumu (gercek kaynaklardan)."""
    out: dict[str, Any] = {"kind": kind}
    try:
        import task_queue
        out["task_queue"] = task_queue.stats()
    except Exception as exc:  # noqa: BLE001
        logger.warning("task_queue.stats okunamadi: %s", exc)
        out["task_queue"] = {}
    try:
        from nirvana import delivery_worker as dw
        out["delivery"] = dw.status_summary()
    except Exception as exc:  # noqa: BLE001
        logger.warning("delivery_worker.status_summary okunamadi: %s", exc)
        out["delivery"] = {}
    return out


def dispatch(limit: int = 2, notify: bool = True) -> dict:
    from nirvana import delivery_worker as dw
    res = dw.run_batch(notify=notify, limit=limit)
    return {"dispatched": res.get("delivered", 0), **res}


def verify(report: dict) -> bool:
    need = ("report_id", "job_id", "chat_id", "domain", "service", "status")
    if not all(report.get(k) for k in need):
        return False
    try:
        from nirvana import delivery_worker as dw
        txt = dw.report_text(report)
        return bool(report["report_id"] in txt and str(report["chat_id"]) in txt)
    except Exception as exc:  # noqa: BLE001 — dogrulama hatasi = red (sessiz True yok)
        logger.warning("rapor dogrulanamadi %s: %s", report.get("report_id"), exc)
        return False


def _deliver_notify_task(task: dict) -> bool:
    """task_queue delivery_notify isleyicisi: raporu musteri sohbetine gonderir."""
    payload = task.get("payload") or {}
    try:
        if isinstance(payload, str):
            import json as _json
            payload = _json.loads(payload)
    except Exception:  # noqa: BLE001
        payload = {}
    chat_id = int((payload or {}).get("chat_id") or 0)
    text = str((payload or {}).get("text") or "")
    if not chat_id or not text:
        return False
    from nirvana import delivery_worker as dw
    return bool(dw.send_customer_message(chat_id, text))


def run_batch(limit: int = 5, notify: bool = True) -> dict[str, Any]:
    from nirvana import delivery_worker as dw
    before = dw.status_summary()
    res = dw.run_batch(notify=notify, limit=limit)
    ok = 0
    queued = 0
    reports = dw.load_reports()
    for rid in res.get("reports", []) or []:
        rep = next((r for r in reports if r.get("report_id") == rid), None)
        if rep and verify(rep):
            ok += 1
        if notify and rep and not rep.get("sent_customer"):
            try:
                import task_queue
                task_queue.enqueue("delivery_notify", {
                    "chat_id": int(rep.get("chat_id") or 0),
                    "report_id": str(rep.get("report_id") or ""),
                    "text": dw.report_text(rep),
                }, max_attempts=5, delay_s=30)
                queued += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("delivery_notify kuyruga yazilamadi: %s", exc)
    tasks: dict[str, Any] = {}
    try:
        import task_queue
        tasks = task_queue.run_due("delivery_notify", _deliver_notify_task,
                                   limit=20, lease_s=300.0, retry_in_s=60.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("delivery_notify kuyrugu islenemedi: %s", exc)
    return {"queue_before": before, "delivery": res, "verified": ok,
            "notify_queued": queued, "notify_tasks": tasks}


if __name__ == "__main__":
    import json
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(run_batch(), ensure_ascii=False, indent=2, default=str))
