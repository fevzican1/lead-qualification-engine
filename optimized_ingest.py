"""Ingest GitHub-optimized target batches and form-worker results pushed to /api/v1/ingest."""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import domain_store
import optimized_payload
import target_pool
import telegram_handoff

logger = logging.getLogger(__name__)

_SUBMITTED_STATUSES = {"submitted", "submitted_confirmed"}


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _normalize_url_key(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    return raw.rstrip("/").lower()


def _is_tr_url(url: str) -> bool:
    exclude = (os.getenv("OUTBOUND_EXCLUDE_REGION") or "").strip().upper()
    if exclude and exclude != "TR":
        return False
    # Varsayilan olarak TR dislanir (OUTBOUND_EXCLUDE_REGION=TR veya bos).
    try:
        from core.premium_markets import is_turkey

        if is_turkey(url):
            return True
    except Exception:
        pass
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        host = ""
    if not host:
        host = url.replace("https://", "").replace("http://", "").split("/")[0].lower()
    return host.endswith(".tr") or ".tr:" in host


@contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    """Linux'ta fcntl ile surecler arasi kilit; Windows'ta no-op."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    locked = False
    try:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            locked = True
        except Exception:
            locked = False
        yield
    finally:
        if locked:
            try:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        fh.close()


def _load_leads(leads_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    if not leads_path.exists():
        return [], None
    try:
        data = json.loads(leads_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("leads.json okunamadi (%s), yeni liste baslatiliyor", exc)
        return [], None
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)], None
    if isinstance(data, dict) and isinstance(data.get("leads"), list):
        return [r for r in data["leads"] if isinstance(r, dict)], data
    logger.warning("leads.json beklenmeyen format (%s), veri kaybini onlemek icin atlandi", type(data).__name__)
    raise RuntimeError("unsupported_leads_schema")


def _save_leads(
    leads_path: Path,
    leads: list[dict[str, Any]],
    wrapper: dict[str, Any] | None,
) -> None:
    leads_path.parent.mkdir(parents=True, exist_ok=True)
    out_obj: Any = leads
    if wrapper is not None:
        out_obj = dict(wrapper)
        out_obj["leads"] = leads
    tmp = leads_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(leads_path)


def ingest_results(payload: dict[str, Any]) -> dict[str, int]:
    """GitHub Actions form-worker'dan gelen SUBMITTED lead'leri Oracle'a yaz.

    Oracle bu sonuçları `leads.json` + `domain_store.processed` içine birleştirir;
    böylece `knowledge.submit_counts()` ve `precision.status()` gerçek görür.
    Taşıma sonrası form gönderimi GitHub'da, TEK doğruluk kaynağı Oracle'da kalır.
    """
    import config

    rows = [r for r in (payload.get("leads") or []) if isinstance(r, dict)]
    if not rows:
        return {"merged": 0, "submitted": 0, "skipped_tr": 0}

    leads_path = Path(config.LEADS_PATH)
    lock_path = leads_path.with_suffix(".lock")
    merged = 0
    submitted = 0
    skipped_tr = 0
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    with _file_lock(lock_path):
        leads, wrapper = _load_leads(leads_path)
        by_url: dict[str, dict[str, Any]] = {}
        for item in leads:
            k = _normalize_url_key(str(item.get("url") or ""))
            if k:
                by_url[k] = item

        for row in rows:
            url = str(row.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            if _is_tr_url(url):
                skipped_tr += 1
                continue

            key = _normalize_url_key(url)
            new_row = dict(row)
            new_row.setdefault("updated_at", now)
            new_row.setdefault("submitted_at", now)
            raw_status = str(new_row.get("status") or "submitted").strip().lower()
            if raw_status == "sent":
                raw_status = "submitted"
            new_row["status"] = raw_status

            existing = by_url.get(key)
            if existing is not None:
                prev_status = str(existing.get("status") or "").strip().lower()
                # Mevcut submitted_confirmed kaydini daha dusuk bir durumla ezme.
                if prev_status == "submitted_confirmed" and raw_status != "submitted_confirmed":
                    new_row["status"] = "submitted_confirmed"
                    raw_status = "submitted_confirmed"
                existing.update(new_row)
            else:
                leads.append(new_row)
                by_url[key] = new_row

            if raw_status in _SUBMITTED_STATUSES:
                submitted += 1

            try:
                domain_store.mark(url, raw_status, source="github-form-worker")
            except Exception as exc:
                logger.warning("domain_store.mark hatasi (%s): %s", url, exc)
            merged += 1

        if merged > 0:
            _save_leads(leads_path, leads, wrapper)

    logger.info(
        "github form-worker results merged=%s submitted=%s skipped_tr=%s",
        merged,
        submitted,
        skipped_tr,
    )
    return {"merged": merged, "submitted": submitted, "skipped_tr": skipped_tr}


def ingest_batch(payload: dict[str, Any]) -> dict[str, int]:
    rows = [row for row in (payload.get("targets") or []) if isinstance(row, dict)]
    if not rows:
        return {
            "accepted": 0,
            "cached": 0,
            "queued": 0,
            "handoffs": 0,
            "auto_approved": 0,
            "skipped_tr": 0,
        }

    handoffs: dict[str, dict[str, Any]] = {}
    cache_rows: list[dict[str, Any]] = []
    queued = 0
    skipped_tr = 0
    accepted = 0

    for row in rows:
        url = str(row.get("url") or "").strip()
        if not url:
            continue
        if _is_tr_url(url):
            skipped_tr += 1
            continue

        accepted += 1
        score = _safe_int(row.get("easy_score"), 0)
        token = str(row.get("telegram_token") or row.get("telegram_start") or "").strip()
        handoff = row.get("handoff")
        if token and isinstance(handoff, dict):
            handoffs[token] = handoff

        source = str(row.get("source") or "payload-optimizer")
        profile = str(row.get("profile") or "optimizer")
        cache_rows.append(row)

        try:
            target_pool.stage_candidate(
                url,
                easy_score=score,
                source=source,
                profile=profile,
            )
        except Exception as exc:
            logger.warning("target_pool.stage_candidate hatasi (%s): %s", url, exc)

        try:
            if domain_store.enqueue(
                url,
                source=source,
                easy_score=score,
                authorized_contact=True,
                form_verified=True,
            ):
                queued += 1
        except Exception as exc:
            logger.warning("domain_store.enqueue hatasi (%s): %s", url, exc)

    cached = optimized_payload.upsert_many(cache_rows) if cache_rows else 0
    handoff_n = telegram_handoff.import_handoffs(handoffs) if handoffs else 0
    approved = target_pool.auto_approve()
    logger.info(
        "Optimized ingest accepted=%s cached=%s queued=%s handoffs=%s auto_approved=%s skipped_tr=%s",
        accepted,
        cached,
        queued,
        handoff_n,
        approved,
        skipped_tr,
    )
    return {
        "accepted": accepted,
        "cached": cached,
        "queued": queued,
        "handoffs": handoff_n,
        "auto_approved": approved,
        "skipped_tr": skipped_tr,
    }
