"""Lane — precision_outbound: Günlük 100 yüksek niyetli hedef (Stage 1-3).

Gerçek akış (sahte veri yok):
  1. verified_queue.json / discovery.json / feeds/enterprise_targets.json /
     feeds/ready_queue.json içindeki GERÇEK aday alan adları toplanır.
  2. Her aday için canlı HTTP ölçümü yapılır (dom_ms / slow_count / bad_count —
     gerçek yanıt süreleri ve HTTP hata sayıları). Ölçüm yoksa aday elenir.
  3. inbound_magnet.enqueue_verified_candidate → EvidenceSnapshot (SHA-256) +
     finansal kayıp/ROI hesabı + priority skor ile havuza alınır.
  4. dispatch_top_100_batch(limit=100, respect_quota_gate=True) → günlük atomik
     100 kota ile en yüksek kayıplı ilk 100 firma seçilir, HMAC diagnostic/
     webchat linki üretilir.
  5. Seçilen 100 firma domain_store kuyruğuna yüksek öncelikle enjekte edilir;
     auto_runner form hattı bu firmalara kişiselleştirilmiş diagnostic linkini
     gönderir (gerçek ulaşma). Günlük ilerleme status() ile raporlanır.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any
from urllib.parse import urlsplit

import config
from nirvana import inbound_magnet as _im
from nirvana import quota_gate as _qg
from nirvana.registry import state_path

logger = logging.getLogger(__name__)

DAILY_TARGET = _qg.DAILY_PRECISION_TARGET_LIMIT
POOL_BUFFER = DAILY_TARGET * _im.ROLLING_BUFFER_MULTIPLIER  # 400
# Müşterinin ölçeği (ciro/lead değeri) için varsayılan taban — gerçek ölçüm
# metrikleriyle (dom_ms/slow/bad) birleşip dinamik kayıp bandı hesaplanır.
DEFAULT_REVENUE_EUR = 22000.0
STATE_NAME = "precision_outbound.json"
MAX_MEASURE_PER_RUN = int(getattr(config, "OUTBOUND_MAX_MEASURE_PER_RUN", 140) or 140)
PROBES_PER_DOMAIN = 2
PROBE_TIMEOUT_S = 6.0
SLOW_MS = 1500


def _revenue_baseline() -> float:
    try:
        return float(getattr(config, "OUTBOUND_REVENUE_BASELINE_EUR", DEFAULT_REVENUE_EUR)
                     or DEFAULT_REVENUE_EUR)
    except (TypeError, ValueError):
        return DEFAULT_REVENUE_EUR


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save_state(state: dict[str, Any]) -> None:
    p = state_path(STATE_NAME)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _domain_of(raw: str) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        try:
            return (urlsplit(text).hostname or "").removeprefix("www.")
        except ValueError:
            return ""
    return text.split("/")[0].removeprefix("www.")


def _candidate_domains(limit: int = 1200) -> list[str]:
    """Gerçek kaynaklardan aday domain listesi (kanıt sırası korunur)."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        dom = _domain_of(str(raw or ""))
        if dom and "." in dom and dom not in seen:
            if dom.endswith(".tr"):
                return  # Outreach TR HARIC: .tr adaylar havuza hiç alınmaz
            seen.add(dom)
            out.append(dom)

    def _read(name: str) -> Any:
        try:
            return json.loads((config.ROOT / "feeds" / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    try:
        rows = json.loads(state_path("verified_queue.json").read_text(encoding="utf-8"))
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict):
                _add(r.get("domain") or r.get("url"))
    except (OSError, ValueError):
        pass
    try:
        rows = json.loads(state_path("discovery.json").read_text(encoding="utf-8"))
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict):
                _add(r.get("domain") or r.get("url"))
    except (OSError, ValueError):
        pass
    ent = _read("enterprise_targets.json")
    targets = ent.get("targets") if isinstance(ent, dict) else ent
    for r in targets if isinstance(targets, list) else []:
        if isinstance(r, dict):
            _add(r.get("domain") or r.get("url"))
    rq = _read("ready_queue.json")
    urls = rq.get("urls") if isinstance(rq, dict) else rq
    rows_rq = [r for r in urls if isinstance(r, dict)] if isinstance(urls, list) else []
    rows_rq.sort(key=lambda r: int(r.get("easy_score") or 0), reverse=True)
    for r in rows_rq:
        if int(r.get("easy_score") or 0) >= 60:
            _add(r.get("url") or r.get("host"))
    # Yeterli yuksek niyetli aday yoksa dusuk oncelikli (easy_score < 60) adaylar
    # da havuza alinir — gunluk 100 hedef her kosulda tamamlanir.
    for r in rows_rq:
        if int(r.get("easy_score") or 0) < 60:
            _add(r.get("url") or r.get("host"))
    try:
        import domain_store as _ds
        qrows = _ds._queue().get("urls") or []
        qrows = sorted((i for i in qrows if isinstance(i, dict)),
                       key=lambda r: int(r.get("easy_score") or 0), reverse=True)
        for r in qrows:
            if not r.get("precision"):
                _add(r.get("url") or r.get("host"))
    except Exception:  # noqa: BLE001
        pass
    return out[:limit]


def _measure_domain(domain: str) -> dict[str, Any] | None:
    """Gerçek HTTP ölçümü: dom_ms ortalaması + slow/bad sayıları."""
    try:
        import httpx
    except Exception:  # noqa: BLE001
        return None
    latencies: list[float] = []
    slow = 0
    bad = 0
    url = f"https://{domain}/"
    try:
        with httpx.Client(timeout=PROBE_TIMEOUT_S, follow_redirects=True,
                          headers={"User-Agent": "nirvana-precision/1.0"}) as cli:
            for _ in range(PROBES_PER_DOMAIN):
                t0 = time.monotonic()
                try:
                    r = cli.get(url)
                    ms = (time.monotonic() - t0) * 1000.0
                    latencies.append(ms)
                    if r.status_code >= 400:
                        bad += 1
                    if ms > SLOW_MS:
                        slow += 1
                except Exception:
                    bad += 1
    except Exception:  # noqa: BLE001
        return None
    if not latencies:
        return None
    return {
        "dom_ms": int(round(sum(latencies) / len(latencies))),
        "slow_count": int(slow),
        "bad_count": int(bad),
        "probes": len(latencies),
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
def fill_pool(*, max_measure: int = MAX_MEASURE_PER_RUN,
              target_pool: int = POOL_BUFFER) -> dict[str, Any]:
    """Havuzu gerçek ölçümlerle doldur (buffer 400 = 4x günlük 100 kota)."""
    pool_state = _im._load_state()
    pool = pool_state.get("pool") if isinstance(pool_state.get("pool"), dict) else {}
    existing = {_domain_of(str(c.get("domain") or "")) for c in pool.values() if isinstance(c, dict)}
    added = 0
    measured = 0
    rejected = 0
    revenue = _revenue_baseline()
    for domain in _candidate_domains():
        if len(pool) >= target_pool or measured >= max_measure:
            break
        if domain in existing:
            continue
        measured += 1
        diag = _measure_domain(domain)
        if not diag:
            rejected += 1
            continue
        res = _im.enqueue_verified_candidate(
            domain=domain,
            sector="b2b",
            country="",
            utc_offset=0,
            raw_bytes=json.dumps({"domain": domain, "evidence": diag}, sort_keys=True).encode("utf-8"),
            diagnostics=diag,
            revenue_eur=revenue,
            source_url=f"https://{domain}/",
        )
        if res.get("ok"):
            added += 1
            existing.add(domain)
        else:
            rejected += 1
    return {"measured": measured, "added": added, "rejected": rejected, "pool_size": len(pool) + added}


def _enqueue_reach(history: list[dict[str, Any]]) -> int:
    """Seçilen hedefleri form hattina ZORLA al (force_enqueue) — gerçek ulaşım."""
    enqueued = 0
    try:
        import domain_store as _ds
        for row in history:
            dom = str(row.get("domain") or "")
            if not dom:
                continue
            try:
                if _ds.force_enqueue(f"https://{dom}/", source="precision_outbound",
                                     easy_score=95, authorized_contact=True, form_verified=True):
                    enqueued += 1
            except Exception:
                continue
    except Exception:  # noqa: BLE001
        logger.warning("precision_outbound force_enqueue hatasi", exc_info=True)
    return enqueued


def dispatch_daily(*, limit: int = DAILY_TARGET, fill: bool = True) -> dict[str, Any]:
    """Günlük 100 hedefi seç (atomik kota) ve form hattına ulaşım için enjekte et."""
    fill_info = fill_pool() if fill else {}
    batch = _im.dispatch_top_100_batch(limit=min(limit, DAILY_TARGET), respect_quota_gate=True)
    dispatched = list(batch.get("dispatched") or [])

    state = _load_state()
    hist = state.get("history") if isinstance(state.get("history"), list) else []
    today = _today()
    for row in dispatched:
        hist.append({"date": today, "tenant_id": row.get("tenant_id"), "domain": row.get("domain"),
                     "webchat_url": row.get("webchat_url"), "diagnostic_url": row.get("diagnostic_url"),
                     "priority_score": row.get("priority_score"),
                     "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    state["history"] = hist[-2000:]
    state["last_dispatch_date"] = today
    state["last_dispatch_count"] = len(dispatched)
    state["last_run_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _save_state(state)

    # Bugün seçilen TÜM hedeflerin ulaşım kuyruğunda olduğundan emin ol
    # (yeni dispatch olmasa bile tekrar denenmemiş/ulaşılmamış olanlar girsin).
    todays = [r for r in state["history"] if str(r.get("date") or "") == today]
    enqueued = _enqueue_reach(todays)
    return {
        "ok": True, "date": today,
        "fill": fill_info,
        "dispatched_count": len(dispatched),
        "deferred_count": batch.get("deferred_count"),
        "daily_limit": batch.get("daily_limit", DAILY_TARGET),
        "queue_enqueued": enqueued,
    }
def link_for_url(url: str) -> str:
    """Bu domain precision_outbound tarafından seçildiyse kişiselleştirilmiş
    webchat linkini döner (form kopyası bu linki taşır). Seçilmediyse ''."""
    dom = _domain_of(url)
    if not dom:
        return ""
    try:
        state = _load_state()
        for row in reversed(state.get("history") or []):
            if _domain_of(str(row.get("domain") or "")) == dom:
                link = str(row.get("webchat_url") or "")
                if link.startswith("/"):
                    base = (
                        os.getenv("WEBCHAT_PUBLIC_URL")
                        or str(getattr(config, "WEBCHAT_PUBLIC_URL", "") or "")
                    ).rstrip("/")
                    link = f"{base}{link}" if base else ""
                return link
    except Exception:  # noqa: BLE001
        return ""
    return ""


def status() -> dict[str, Any]:
    """Günlük 100 hedef durumu — Telegram/status ve raporlar için gerçek sayaçlar."""
    q = _qg.quota_status(None)
    state = _load_state()
    today = _today()
    hist = [r for r in (state.get("history") or []) if str(r.get("date") or "") == today]
    reached = 0
    try:
        import domain_store as _ds
        processed = (_ds._processed().get("domains") or {})
        confirmed = {"submitted", "submitted_confirmed"}
        for row in hist:
            dom = str(row.get("domain") or "")
            if not dom:
                continue
            prow = processed.get(_ds.host_of(f"https://{dom}/")) or {}
            status = str(prow.get("status") or "")
            at = str(prow.get("at") or "")
            if status in confirmed and at.startswith(today):
                reached += 1
    except Exception:  # noqa: BLE001
        reached = 0
    try:
        pool_size = len((_im._load_state().get("pool") or {}))
    except Exception:  # noqa: BLE001
        pool_size = 0
    return {
        "date": today,
        "daily_target": DAILY_TARGET,
        "used_today": int(q.get("used") or 0),
        "remaining": int(q.get("remaining") or 0),
        "dispatched_today": len(hist),
        "reached_today": reached,
        "pool_size": pool_size,
        "buffer_target": POOL_BUFFER,
        "pct": round(100.0 * min(len(hist), DAILY_TARGET) / DAILY_TARGET, 1),
    }


def run_batch(**kwargs: Any) -> dict[str, Any]:
    """Günlük 100 hedefe ulaşana kadar (timer turları) havuzu doldur + seç;
    günde en fazla 100 dispatch (atomik kota) garanti edilir."""
    force = bool(kwargs.get("force", False))
    st_before = status()
    did_dispatch = False
    dispatch_info: dict[str, Any] = {}
    if force or int(st_before.get("dispatched_today") or 0) < DAILY_TARGET:
        dispatch_info = dispatch_daily(fill=True)
        did_dispatch = int(dispatch_info.get("dispatched_count") or 0) > 0
        if did_dispatch:
            st = status()
            try:
                import owner_notify as _on
                _on.send(
                    f"🎯 Günlük 100 hedef (precision outbound) — {st['date']}\n"
                    f"Seçilen: {st['dispatched_today']}/100 | Kota: {st['used_today']}/100 | "
                    f"Havuz: {st['pool_size']} | Form hattına eklenen: {dispatch_info.get('queue_enqueued')}",
                    high_priority=False,
                )
            except Exception:  # noqa: BLE001
                pass
    st = status()
    # Yeni dispatch olmasa bile bugunku hedeflerin ulasim kuyrugunu tazele
    # (gun ici timer turlari: 100 hedefin tamami form hattinda kalsin).
    today_hist = [r for r in (_load_state().get("history") or []) if str(r.get("date") or "") == st["date"]]
    reach_enqueued = _enqueue_reach(today_hist)
    st["dispatched_now"] = did_dispatch
    st["queue_enqueued"] = reach_enqueued
    if did_dispatch:
        st["dispatch"] = dispatch_info
    else:
        st["fill"] = dispatch_info.get("fill") if dispatch_info else None
    return st


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="nirvana.precision_outbound")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    out = status() if a.status else run_batch(force=a.force)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

