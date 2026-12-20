"""Ingest GitHub-optimized target batches pushed to /api/v1/ingest."""

from __future__ import annotations

import logging
from typing import Any

import domain_store
import optimized_payload
import target_pool
import telegram_handoff

logger = logging.getLogger(__name__)


def ingest_results(payload: dict[str, Any]) -> dict[str, int]:
    """GitHub Actions form-worker'dan gelen SUBMITTED lead'leri Oracle'a yaz.

    Oracle bu sonuçları `leads.json` + `domain_store.processed` içine birleştirir;
    böylece `knowledge.submit_counts()` ve `precision.status()` gerçek görür.
    Taşıma sonrası form gönderimi GitHub'da, TEK doğruluk kaynağı Oracle'da kalır.
    """
    import time

    import config

    rows = [r for r in (payload.get("leads") or []) if isinstance(r, dict)]
    if not rows:
        return {"merged": 0, "submitted": 0}

    leads_path = config.LEADS_PATH
    leads: list[dict[str, Any]] = []
    try:
        data = __import__("json").loads(leads_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            leads = data
    except Exception:
        leads = []

    by_url = {str(r.get("url") or "").rstrip("/").lower(): r for r in leads if isinstance(r, dict)}
    merged = 0
    submitted = 0
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for row in rows:
        url = str(row.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        key = url.rstrip("/").lower()
        row = dict(row)
        row.setdefault("updated_at", now)
        row.setdefault("submitted_at", now)
        status = str(row.get("status") or "submitted")
        if status in ("submitted", "submitted_confirmed"):
            row["status"] = status
            submitted += 1
        if key in by_url:
            by_url[key].update(row)
        else:
            leads.append(row)
            by_url[key] = row
        try:
            domain_store.mark(url, status, source="github-form-worker")
        except Exception:
            pass
        merged += 1

    tmp = leads_path.with_suffix(".tmp")
    tmp.write_text(__import__("json").dumps(leads, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(leads_path)
    logger.info("github form-worker results merged=%s submitted=%s", merged, submitted)
    return {"merged": merged, "submitted": submitted}


def ingest_batch(payload: dict[str, Any]) -> dict[str, int]:
    rows = [row for row in (payload.get("targets") or []) if isinstance(row, dict)]
    if not rows:
        return {"accepted": 0, "cached": 0, "queued": 0, "handoffs": 0}

    handoffs: dict[str, dict[str, Any]] = {}
    cache_rows: list[dict[str, Any]] = []
    queued = 0
    for row in rows:
        url = str(row.get("url") or "").strip()
        if not url:
            continue
        score = int(row.get("easy_score") or 0)
        token = str(row.get("telegram_token") or row.get("telegram_start") or "").strip()
        handoff = row.get("handoff")
        if token and isinstance(handoff, dict):
            handoffs[token] = handoff
        cache_rows.append(row)
        target_pool.stage_candidate(
            url,
            easy_score=score,
            source=str(row.get("source") or "payload-optimizer"),
            profile=str(row.get("profile") or "optimizer"),
        )
        if domain_store.enqueue(
            url,
            source=str(row.get("source") or "payload-optimizer"),
            easy_score=score,
            authorized_contact=True,
            form_verified=True,
        ):
            queued += 1

    cached = optimized_payload.upsert_many(cache_rows)
    handoff_n = telegram_handoff.import_handoffs(handoffs)
    approved = target_pool.auto_approve()
    logger.info(
        "Optimized ingest accepted=%s cached=%s queued=%s handoffs=%s auto_approved=%s",
        len(rows),
        cached,
        queued,
        handoff_n,
        approved,
    )
    return {
        "accepted": len(rows),
        "cached": cached,
        "queued": queued,
        "handoffs": handoff_n,
        "auto_approved": approved,
    }
