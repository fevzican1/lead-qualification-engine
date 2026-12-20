"""
Processed-domain table + unprocessed lead queue (JSON, no extra DB).

Keeps the agent from re-hitting submitted/CAPTCHA/opt-out sites and gives
discovery a place to drop fresh URLs without touching Chromium.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import config
import optout

logger = logging.getLogger(__name__)

PROCESSED_PATH = config.ROOT / "processed_domains.json"
QUEUE_PATH = config.ROOT / "unprocessed_leads.json"
BUDGET_PATH = config.ROOT / "http_budget.json"

ENTERPRISE = {
    "salesforce.com",
    "hubspot.com",
    "stripe.com",
    "shopify.com",
    "woocommerce.com",
    "zendesk.com",
    "intercom.com",
    "twilio.com",
    "datadoghq.com",
    "snowflake.com",
    "databricks.com",
    "mongodb.com",
    "cloudflare.com",
    "atlassian.com",
    "adobe.com",
    "microsoft.com",
    "google.com",
    "amazon.com",
    "amazon.com.tr",
    "oracle.com",
    "apple.com",
    "meta.com",
    "facebook.com",
    "trendyol.com",
    "hepsiburada.com",
    "n11.com",
    "getir.com",
    "yemeksepeti.com",
    "sahibinden.com",
    "aliexpress.com",
    "ebay.com",
    "sap.com",
    "ibm.com",
    "workday.com",
    "servicenow.com",
    "klaviyo.com",
    "mailchimp.com",
    "sendgrid.com",
    "turkcell.com.tr",
    "vodafone.com.tr",
    "turktelekom.com.tr",
    "lcw.com",
    "lcwaikiki.com",
    "migros.com.tr",
    "carrefoursa.com",
    "mediamarkt.com.tr",
    "arcelik.com.tr",
    "vestel.com.tr",
    "beko.com.tr",
    "teknosa.com",
    "samsung.com",
    "samsung.com.tr",
    "defacto.com.tr",
    "mavi.com",
    "flo.com.tr",
    "gratis.com",
    "boyner.com.tr",
    "vakko.com",
    "beymen.com",
    "vatanbilgisayar.com",
    "sinsay.com.tr",
    "reserved.com.tr",
    "bershka.com.tr",
    "stradivarius.com.tr",
    "pullandbear.com.tr",
    "massimodutti.com.tr",
    "oysho.com.tr",
    "jackjones.com.tr",
    "sephora.com.tr",
    "watsons.com.tr",
    "rossmann.com.tr",
    "karaca.com",
    "englishhome.com",
    "madamecoco.com",
    "pttavm.com",
    "ciceksepeti.com",
    "pazarama.com",
    "kitapyurdu.com",
    "dr.com.tr",
}

NOISE = {
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "youtube.com",
    "youtu.be",
    "twitter.com",
    "x.com",
    "tiktok.com",
    "pinterest.com",
    "reddit.com",
    "wikipedia.org",
    "duckduckgo.com",
    "bing.com",
    "google.com",
    "google.com.tr",
    "yahoo.com",
    "yandex.com",
    "yandex.com.tr",
    "baidu.com",
    "github.com",
    "gitlab.com",
    "medium.com",
    "quora.com",
    "googleapis.com",
    "gstatic.com",
    "googleusercontent.com",
    "schema.org",
    "w3.org",
    "jsdelivr.net",
    "unpkg.com",
    "cloudfront.net",
    "fontawesome.com",
    "cookiebot.com",
    "hotjar.com",
    "doubleclick.net",
    "googletagmanager.com",
    "t.me",
    "whatsapp.com",
    "apple.com",
    "1001demo.com.tr",
}

TERMINAL = {
    "submitted",
    "submitted_confirmed",
    "submitted_unconfirmed",
    "skipped_captcha",
    "skipped_no_form",
    "skipped_no_open_form",
    "skipped_unsubscribed",
    "skipped_enterprise",
    "skipped_submit_failed",
    "skipped_unreachable",
    "skipped_unauthorized",
    # No fillable form; a contact address was extracted and handed to the
    # e-mail worker (leads.json carries contact_emails). Never re-queued for
    # the form lane, never counted against the submit quota.
    "mailto_extracted",
}

DEAD_QUEUE = {
    "skipped_captcha",
    "skipped_no_form",
    "skipped_no_open_form",
    "skipped_unreachable",
    "skipped_enterprise",
    "mailto_extracted",
}
RETRYABLE_NO_SEND = frozenset({"skipped_unreachable"})
# Starvation recycle: single-visit "no form" verdicts are often transient
# (slow site, bot blip, page timeout). Never recycle hosts where a message
# was actually sent (submitted*/submit_failed/unsubscribed).
RECYCLABLE_NO_SEND = frozenset(
    {"skipped_no_form", "skipped_captcha", "skipped_no_open_form"}
)
RETRY_COOLDOWN = timedelta(hours=12)
RECYCLE_COOLDOWN = timedelta(hours=48)
MAX_RECYCLES = 2


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_ts(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        stamp = datetime.fromisoformat(text)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)
    except ValueError:
        return None


def _queue_cap() -> int:
    return int(getattr(config, "QUEUE_MAX", 250) or 250)


def host_of(url: str) -> str:
    raw = (url or "").strip()
    if raw and "://" not in raw:
        raw = "https://" + raw
    host = (urlparse(raw).hostname or "").lower()
    return host.removeprefix("www.")


def origin_url(url: str) -> str:
    raw = (url or "").strip()
    if raw and not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    if not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


def is_enterprise(url: str) -> bool:
    host = host_of(url)
    return any(host == d or host.endswith("." + d) for d in ENTERPRISE)


def is_noise(url: str) -> bool:
    host = host_of(url)
    if not host or "." not in host:
        return True
    if "demo" in host.split(".")[0] or "1001demo" in host:
        return True
    if re.match(r"^[0-9a-f]{5,12}(?:-[0-9a-z]{1,6})?\.myshopify\.com$", host, re.I):
        return True
    return any(host == d or host.endswith("." + d) for d in NOISE) or host.endswith(".gov") or host.endswith(".gov.tr")


def _load_json(path, default):
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        logger.warning("Corrupt %s — starting fresh", path.name)
        return default
    return data if isinstance(data, type(default)) else default


def _save_json(path, data) -> None:
    # PID-suffixed tmp: two Oracle services (feed-sync timer + ingest) write
    # the same json files concurrently; a shared tmp name made them race.
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _processed() -> dict[str, Any]:
    data = _load_json(PROCESSED_PATH, {"domains": {}})
    if "domains" not in data or not isinstance(data["domains"], dict):
        data["domains"] = {}
    return data


def _queue() -> dict[str, Any]:
    data = _load_json(QUEUE_PATH, {"urls": []})
    if "urls" not in data or not isinstance(data["urls"], list):
        data["urls"] = []
    return data


def is_processed(url: str) -> bool:
    host = host_of(url)
    if not host:
        return True
    if is_enterprise(url) or is_noise(url) or optout.is_url_opted_out(url):
        return True
    row = (_processed().get("domains") or {}).get(host)
    return bool(row) and str(row.get("status") or "") != "retrying"


def requeue_if_retryable(url: str) -> bool:
    """Allow one cooldown retry only for hosts where no form was sent."""
    host = host_of(url)
    if not host or is_enterprise(url) or is_noise(url) or optout.is_url_opted_out(url):
        return False
    data = _processed()
    domains = data.get("domains") or {}
    row = domains.get(host)
    if not isinstance(row, dict):
        return False
    status = str(row.get("status") or "")
    if status not in RETRYABLE_NO_SEND or int(row.get("retry_count") or 0) >= 1:
        return False
    stamp = _parse_ts(str(row.get("at") or ""))
    if stamp is not None and datetime.now(timezone.utc) - stamp < RETRY_COOLDOWN:
        return False
    row["status"] = "retrying"
    row["retry_count"] = 1
    row["retry_at"] = utc_now()
    data["domains"] = domains
    data["updated_at"] = utc_now()
    _save_json(PROCESSED_PATH, data)
    return True


def recycle_no_send(url: str, *, budget: list[int] | None = None, starve: bool = False) -> bool:
    """Starvation recycle: no-form/captcha hosts get one more visit.

    Only hosts where no message was ever sent, last attempt older than
    RECYCLE_COOLDOWN (or immediately when ``starve``), and fewer than
    MAX_RECYCLES prior recycles. Keeps the fuel tank alive when fresh
    discovery is thin, without any new probing.

    ``starve`` is set when the queue is critically empty (fuel==0): security
    is preserved because (a) only RECYCLABLE_NO_SEND statuses re-enter and
    (b) MAX_RECYCLES still bounds the total revisits. Banner/captcha verdicts
    are frequently transient, so a fast retry is safe when the tank is empty.
    """
    host = host_of(url)
    if not host or is_enterprise(url) or is_noise(url) or optout.is_url_opted_out(url):
        return False
    if budget is not None and budget[0] <= 0:
        return False
    data = _processed()
    domains = data.get("domains") or {}
    row = domains.get(host)
    if not isinstance(row, dict):
        return False
    if str(row.get("status") or "") not in RECYCLABLE_NO_SEND:
        return False
    if int(row.get("recycle_count") or 0) >= MAX_RECYCLES:
        return False
    stamps = [str(row.get("at") or ""), str(row.get("retry_at") or ""), str(row.get("recycle_at") or "")]
    last = max((t for t in (_parse_ts(s) for s in stamps) if t is not None), default=None)
    if last is not None and datetime.now(timezone.utc) - last < RECYCLE_COOLDOWN and not starve:
        return False
    row["status"] = "retrying"
    row["recycle_count"] = int(row.get("recycle_count") or 0) + 1
    row["recycle_at"] = utc_now()
    data["domains"] = domains
    data["updated_at"] = utc_now()
    _save_json(PROCESSED_PATH, data)
    if budget is not None:
        budget[0] -= 1
    return True


def is_deferred(url: str) -> bool:
    """Return whether a queue lease is still active for this host."""
    host = host_of(url)
    if not host:
        return True
    now = datetime.now(timezone.utc)
    for row in _queue().get("urls") or []:
        if not isinstance(row, dict) or host_of(str(row.get("url") or "")) != host:
            continue
        next_try = _parse_ts(str(row.get("next_try") or ""))
        if next_try is not None and next_try > now:
            return True
    return False


def mark(url: str, status: str, *, source: str = "pipeline") -> None:
    host = host_of(url)
    if not host:
        return
    data = _processed()
    data["domains"][host] = {
        "status": status,
        "source": source,
        "at": utc_now(),
        "url": origin_url(url),
    }
    data["updated_at"] = utc_now()
    _save_json(PROCESSED_PATH, data)
    dequeue(url)


def unmark(url: str) -> None:
    """Put a host back in play (used when a submit-map fail is retried with a better filler)."""
    host = host_of(url)
    if not host:
        return
    data = _processed()
    domains = data.get("domains") or {}
    if host not in domains:
        return
    domains.pop(host, None)
    data["domains"] = domains
    data["updated_at"] = utc_now()
    _save_json(PROCESSED_PATH, data)


def hydrate_from_leads(leads: list[dict[str, Any]] | None = None) -> int:
    if leads is None:
        path = config.LEADS_PATH
        if not path.exists():
            return 0
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return 0
        leads = payload if isinstance(payload, list) else []
    n = 0
    data = _processed()
    for item in leads:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        host = host_of(url)
        status = str(item.get("status") or "")
        if not host or status not in TERMINAL:
            continue
        rationale = str(item.get("fit_rationale") or item.get("error") or "").lower()
        if status == "skipped_no_form" and (
            "http probe failed" in rationale or "no chromium" in rationale
        ):
            continue
        if host not in data["domains"]:
            data["domains"][host] = {
                "status": status,
                "source": "leads.json",
                "at": utc_now(),
                "url": origin_url(url),
            }
            n += 1
    if n:
        data["updated_at"] = utc_now()
        _save_json(PROCESSED_PATH, data)
        logger.info("Hydrated %s processed domain(s) from leads.json", n)
    return n


def prune_dead_queue(leads: list[dict[str, Any]] | None = None) -> int:
    """Drop CAPTCHA / no-form hosts from the live queue so HTTP spends on form sites."""
    if leads is None:
        path = config.LEADS_PATH
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                payload = []
            leads = payload if isinstance(payload, list) else []
        else:
            leads = []
    processed = _processed()
    domains = processed.setdefault("domains", {})
    marked = 0
    for item in leads:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "")
        url = str(item.get("url") or "")
        host = host_of(url)
        if status not in DEAD_QUEUE or not host:
            continue
        if status == "skipped_no_form":
            why = str(item.get("fit_rationale") or item.get("error") or "").lower()
            if "http probe failed" in why or "no chromium" in why:
                continue
        existing = domains.get(host)
        if isinstance(existing, dict) and str(existing.get("status") or "") in TERMINAL:
            continue
        domains[host] = {
            "status": status,
            "source": "dead-prune",
            "at": utc_now(),
            "url": origin_url(url),
        }
        marked += 1
    if marked:
        processed["domains"] = domains
        processed["updated_at"] = utc_now()
        _save_json(PROCESSED_PATH, processed)
    data = _queue()
    kept: list[Any] = []
    extra = 0
    for row in data.get("urls") or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "")
        if is_processed(url):
            extra += 1
            continue
        kept.append(row)
    if extra:
        data["urls"] = kept
        data["updated_at"] = utc_now()
        _save_json(QUEUE_PATH, data)
    if marked or extra:
        logger.info(
            "Dead-lead prune: marked %s, dequeued %s, depth=%s",
            marked,
            extra,
            len(kept) if extra else queue_depth(),
        )
    return extra


def purge_unverified_queue() -> int:
    """Drop legacy feed rows that never passed harvest form preflight.

    Keep high-score authorized rows — Chromium will verify them in-browser.
    """
    min_keep = int(getattr(config, "CHROMIUM_DIRECT_MIN", 65) or 65)
    data = _queue()
    kept: list[Any] = []
    dropped = 0
    for row in data.get("urls") or []:
        if not isinstance(row, dict):
            continue
        source = str(row.get("source") or "")
        if source in {"targets.txt", "catalog"}:
            kept.append(row)
            continue
        if row.get("form_verified"):
            kept.append(row)
            continue
        if row.get("authorized_contact") and int(row.get("easy_score") or 0) >= min_keep:
            kept.append(row)
            continue
        dropped += 1
    if dropped:
        data["urls"] = kept
        data["updated_at"] = utc_now()
        _save_json(QUEUE_PATH, data)
        logger.info("Purged %s unverified queue row(s), depth=%s", dropped, len(kept))
    return dropped


def prune_enterprise_queue() -> int:
    """Drop retail giants that leaked into the catalog — they never buy a $200 bridge."""
    data = _queue()
    keep: list[dict[str, Any]] = []
    dropped = 0
    for row in data.get("urls") or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "")
        if is_enterprise(url) or is_noise(url):
            mark(url, "skipped_enterprise", source="catalog-giant")
            dropped += 1
            continue
        keep.append(row)
    if dropped:
        data["urls"] = keep
        data["updated_at"] = utc_now()
        _save_json(QUEUE_PATH, data)
        logger.info("Pruned %s enterprise/noise host(s) from queue", dropped)
    return dropped


def _turkey_blocked(url: str, text: str = "") -> bool:
    """TR domainlerini kaynağında engelle (Outreach TR hariç) — kuyruğa hiç girmesin."""
    try:
        from core import premium_markets as _pm
        return bool(_pm.is_turkey(str(url or ""), str(text or "")))
    except Exception:  # noqa: BLE001 — premium_markets yoksa fail-open
        return False


def purge_turkey() -> int:
    """Kuyruktaki TR domainlerini temizle + processed olarak işaretle (kalıcı hariç tutma)."""
    data = _queue()
    urls = data.get("urls") or []
    keep: list[dict[str, Any]] = []
    dropped = 0
    for item in urls:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        if _turkey_blocked(url):
            dropped += 1
            try:
                mark(url, "skipped_tr_excluded", source="purge_turkey")
            except Exception:  # noqa: BLE001
                pass
        else:
            keep.append(item)
    if dropped:
        data["urls"] = keep
        data["updated_at"] = utc_now()
        _save_json(QUEUE_PATH, data)
        logger.info("Purged %s TR host(s) from queue", dropped)
    return dropped


def enqueue(
    url: str,
    *,
    source: str = "discovery",
    easy_score: int = 40,
    authorized_contact: bool | None = None,
    form_verified: bool | None = None,
) -> bool:
    url = origin_url(url)
    if _turkey_blocked(url):
        return False
    if not url or is_processed(url) or is_enterprise(url) or is_noise(url):
        return False
    if optout.is_url_opted_out(url):
        return False
    if authorized_contact is None:
        min_auto = int(getattr(config, "FEED_MIN_SCORE", 80) or 80)
        authorized = source == "targets.txt" or int(easy_score) >= min_auto
    else:
        authorized = bool(authorized_contact)
    data = _queue()
    host = host_of(url)
    for item in data["urls"]:
        if not isinstance(item, dict):
            continue
        if host_of(str(item.get("url") or "")) != host:
            continue
        prev = int(item.get("easy_score") or 0)
        changed = False
        if authorized and item.get("authorized_contact") is not True:
            item["authorized_contact"] = True
            item["source"] = source
            changed = True
        if easy_score > prev:
            item["easy_score"] = int(easy_score)
            changed = True
        if form_verified is True and item.get("form_verified") is not True:
            item["form_verified"] = True
            changed = True
        if changed:
            data["updated_at"] = utc_now()
            _save_json(QUEUE_PATH, data)
        return False
    if len(data["urls"]) >= _queue_cap():
        if not _evict_low_score(data, below=int(getattr(config, "EASY_SCORE_MIN", 55) or 55)):
            return False
    row: dict[str, Any] = {
        "url": url,
        "source": source,
        "authorized_contact": authorized,
        "queued_at": utc_now(),
        "fails": 0,
        "easy_score": int(easy_score),
    }
    if form_verified is True:
        row["form_verified"] = True
    data["urls"].append(row)
    data["updated_at"] = utc_now()
    _save_json(QUEUE_PATH, data)
    return True


def force_enqueue(
    url: str,
    *,
    source: str = "precision_outbound",
    easy_score: int = 95,
    authorized_contact: bool = True,
    form_verified: bool = True,
) -> bool:
    """Precision 100 hedeflerini form hattina ZORLA alir (gercek ulasim).

    Standart enqueue is_processed() true olan (daha once denenmis ama form
    GONDERILEMEMIS) hedefleri atlar; bu yuzden secilen 100 hedef kuyruga hic
    girmiyor ve 'ulasilan 0' kaliyordu. Bu fonksiyon:
      * onayli gonderim (submitted/submitted_confirmed) varmis -> False (mukerrer yok)
      * aksi halde processed kaydini temizler, kuyruk satirini yuksek oncelikle
        gunceller/ekler -> True (pipeline bu turda gonderir).
    """
    raw = origin_url(url)
    if _turkey_blocked(raw):
        return False
    if not raw or is_enterprise(raw) or is_noise(raw) or optout.is_url_opted_out(raw):
        return False
    host = host_of(raw)
    if not host:
        return False
    confirmed = {"submitted", "submitted_confirmed"}
    data = _processed()
    domains = data.get("domains") or {}
    row = domains.get(host)
    if isinstance(row, dict) and str(row.get("status") or "") in confirmed:
        return False  # bugun/zaten ulasildi
    if isinstance(row, dict):
        domains.pop(host, None)
        data["domains"] = domains
        data["updated_at"] = utc_now()
        _save_json(PROCESSED_PATH, data)
    await_data = _queue()
    urls = await_data.get("urls") or []
    for item in urls:
        if isinstance(item, dict) and host_of(str(item.get("url") or "")) == host:
            item["easy_score"] = max(int(item.get("easy_score") or 0), int(easy_score))
            item["authorized_contact"] = bool(authorized_contact)
            item["form_verified"] = bool(form_verified)
            item["source"] = source
            item["precision"] = True
            item["requeued_at"] = utc_now()
            await_data["updated_at"] = utc_now()
            _save_json(QUEUE_PATH, await_data)
            return True
    # Kuyruk tavani doluysa en dusuk skorlu (precision olmayan) satiri tahliye et.
    if len(urls) >= _queue_cap():
        victim_i = -1
        victim_score = 10 ** 9
        for idx, item in enumerate(urls):
            if not isinstance(item, dict) or item.get("precision") is True:
                continue
            sc = int(item.get("easy_score") or 0)
            if sc < victim_score:
                victim_score = sc
                victim_i = idx
        if victim_i >= 0:
            urls.pop(victim_i)
        else:
            logger.warning("precision force_enqueue: kuyruk tavani dolu ve tahliye edilecek satir yok")
    await_data.setdefault("urls", []).append({
        "url": raw,
        "source": source,
        "authorized_contact": bool(authorized_contact),
        "form_verified": bool(form_verified),
        "queued_at": utc_now(),
        "requeued_at": utc_now(),
        "precision": True,
        "fails": 0,
        "easy_score": int(easy_score),
    })
    await_data["updated_at"] = utc_now()
    _save_json(QUEUE_PATH, await_data)
    return True


def _evict_low_score(data: dict[str, Any], *, below: int) -> bool:
    worst_i = -1
    worst_score = below
    for index, item in enumerate(data.get("urls") or []):
        if not isinstance(item, dict):
            continue
        score = int(item.get("easy_score") or 0)
        if score < worst_score:
            worst_score = score
            worst_i = index
    if worst_i < 0:
        return False
    data["urls"].pop(worst_i)
    logger.info("Evicted low-score queue row (score=%s) to make room", worst_score)
    return True


def defer(
    url: str,
    *,
    hours: float | None = None,
    reason: str = "http_fail",
    count_fail: bool = True,
    easy_score: int | None = None,
) -> None:
    """Leave the host in queue for a later retry. After 3 counted fails, mark terminal."""
    if hours is None:
        minutes = max(5, int(getattr(config, "DEFER_MINUTES", 20) or 20))
        wait = timedelta(minutes=minutes)
    else:
        wait = timedelta(hours=hours)
    host = host_of(url)
    if not host:
        return
    data = _queue()
    item = None
    rest: list[dict[str, Any]] = []
    for row in data["urls"]:
        if not isinstance(row, dict):
            continue
        if host_of(str(row.get("url") or "")) == host:
            item = row
        else:
            rest.append(row)
    if item is None:
        item = {"url": origin_url(url), "source": "defer", "queued_at": utc_now()}
    fails = int(item.get("fails") or 0)
    if count_fail:
        fails += 1
        if fails >= 3:
            mark(url, "skipped_no_form", source="probe-retry-exhausted")
            return
    nxt = datetime.now(timezone.utc) + wait
    item["fails"] = fails
    item["defer_reason"] = reason
    item["next_try"] = nxt.replace(microsecond=0).isoformat()
    if easy_score is not None:
        item["easy_score"] = int(easy_score)
    data["urls"] = rest + [item]
    data["updated_at"] = utc_now()
    _save_json(QUEUE_PATH, data)


def clamp_long_defers() -> int:
    """Pull next_try back if it is longer than DEFER_MINUTES (old 8h window)."""
    minutes = max(5, int(getattr(config, "DEFER_MINUTES", 20) or 20))
    now = datetime.now(timezone.utc)
    cap = now + timedelta(minutes=minutes)
    data = _queue()
    changed = 0
    for row in data.get("urls") or []:
        if not isinstance(row, dict):
            continue
        nxt = _parse_ts(str(row.get("next_try") or ""))
        if nxt is None or nxt <= cap:
            continue
        row["next_try"] = now.replace(microsecond=0).isoformat()
        changed += 1
    if changed:
        data["updated_at"] = utc_now()
        _save_json(QUEUE_PATH, data)
        logger.info("Clamped %s long defer(s) to now (max %s min)", changed, minutes)
    return changed


def reclaim_false_kills() -> int:
    """HEAD/403 'discovery-dead' marks were not real no-form skips — put them back in play."""
    data = _processed()
    domains = data.get("domains") or {}
    keep: dict[str, Any] = {}
    removed = 0
    for host, row in domains.items():
        source = str((row or {}).get("source") or "") if isinstance(row, dict) else ""
        if source in {"discovery-dead", "probe-retry-exhausted"}:
            removed += 1
            continue
        keep[host] = row
    if removed:
        data["domains"] = keep
        data["updated_at"] = utc_now()
        _save_json(PROCESSED_PATH, data)
        logger.info("Reclaimed %s false-dead domain(s) for requeue", removed)
    return removed


def dequeue(url: str) -> None:
    host = host_of(url)
    data = _queue()
    kept = [
        item
        for item in data["urls"]
        if isinstance(item, dict) and host_of(str(item.get("url") or "")) != host
    ]
    if len(kept) != len(data["urls"]):
        data["urls"] = kept
        data["updated_at"] = utc_now()
        _save_json(QUEUE_PATH, data)


def pending_rows(*, limit: int = 40, min_easy: int = 0, max_easy: int | None = None) -> list[dict[str, Any]]:
    """Ready queue rows, highest easy_score first. Does not dequeue."""
    data = _queue()
    now = datetime.now(timezone.utc)
    seen: set[str] = set()
    ready: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    for item in data["urls"]:
        if not isinstance(item, dict):
            continue
        url = origin_url(str(item.get("url") or ""))
        host = host_of(url)
        if not url or host in seen or is_processed(url):
            continue
        seen.add(host)
        row = {
            "url": url,
            "source": item.get("source") or "queue",
            "queued_at": item.get("queued_at"),
            "fails": int(item.get("fails") or 0),
            "easy_score": int(item.get("easy_score") or 0),
            "authorized_contact": bool(item.get("authorized_contact")),
            "form_verified": bool(item.get("form_verified")),
            "precision": bool(item.get("precision")),
            "next_try": item.get("next_try"),
            "defer_reason": item.get("defer_reason"),
        }
        nxt = _parse_ts(str(item.get("next_try") or ""))
        if nxt is not None and nxt > now:
            waiting.append(row)
            continue
        ready.append(row)
    ready.sort(
        key=lambda row: (
            -int(row.get("easy_score") or 0),
            int(row.get("fails") or 0),
            str(row.get("queued_at") or ""),
        )
    )
    data["urls"] = ready + waiting
    data["updated_at"] = utc_now()
    _save_json(QUEUE_PATH, data)
    out: list[dict[str, Any]] = []
    for row in ready:
        score = int(row.get("easy_score") or 0)
        if score < int(min_easy or 0):
            continue
        if max_easy is not None and score >= int(max_easy):
            continue
        out.append(row)
        if len(out) >= limit:
            break
    return out


def pending_urls(*, limit: int = 40) -> list[str]:
    """Return up to `limit` ready queue URLs without dropping them (pipeline still owns them)."""
    return [str(row["url"]) for row in pending_rows(limit=limit)]


def cooling_rows(*, limit: int = 100) -> list[dict[str, Any]]:
    """SOĞUMA HAVUZU: ``next_try`` süresi henüz dolmamış (dinlenen) hedefler.

    Ana motor bu satırları GÖRMEZ (``pending_rows`` yalnız hazırları verir);
    süre dolduğunda hedef sessizce yeniden deneme havuzuna döner. Bu okuma
    hiçbir şeyi değiştirmez (güvenli teşhis).
    """
    data = _queue()
    now = datetime.now(timezone.utc)
    out: list[dict[str, Any]] = []
    for item in data.get("urls") or []:
        if not isinstance(item, dict):
            continue
        nxt = _parse_ts(str(item.get("next_try") or ""))
        if nxt is None or nxt <= now:
            continue
        out.append({
            "url": origin_url(str(item.get("url") or "")),
            "host": host_of(str(item.get("url") or "")),
            "reason": str(item.get("defer_reason") or "deferred"),
            "next_try": item.get("next_try"),
        })
        if len(out) >= int(limit):
            break
    return out


def cooling_stats() -> dict[str, Any]:
    """Soğuma havuzu özeti: toplam, neden dağılımı, en yakın dönüş (sn)."""
    rows = cooling_rows()
    now = datetime.now(timezone.utc)
    reasons: dict[str, int] = {}
    soonest: float | None = None
    for row in rows:
        reasons[row["reason"]] = reasons.get(row["reason"], 0) + 1
        nxt = _parse_ts(str(row.get("next_try") or ""))
        if nxt is None:
            continue
        secs = (nxt - now).total_seconds()
        if secs > 0 and (soonest is None or secs < soonest):
            soonest = secs
    return {
        "cooling": len(rows),
        "reasons": reasons,
        "soonest_return_s": round(soonest, 1) if soonest is not None else None,
    }


def prune_noise_queue() -> int:
    """Drop demo / hash-Shopify / gov junk already sitting in the live queue."""
    data = _queue()
    keep: list[dict[str, Any]] = []
    dropped = 0
    for row in data.get("urls") or []:
        if not isinstance(row, dict):
            dropped += 1
            continue
        url = str(row.get("url") or "")
        if is_noise(url):
            dropped += 1
            continue
        keep.append(row)
    if dropped:
        data["urls"] = keep
        data["updated_at"] = utc_now()
        _save_json(QUEUE_PATH, data)
        logger.info("Pruned %s noise host(s) from queue; depth=%s", dropped, len(keep))
    return dropped


def evict_below(score: int) -> int:
    """Drop low-score junk so catalog/discovery can refill. No HTTP."""
    floor = max(0, int(score))
    data = _queue()
    keep: list[dict[str, Any]] = []
    dropped = 0
    for row in data.get("urls") or []:
        if not isinstance(row, dict):
            dropped += 1
            continue
        if int(row.get("easy_score") or 0) < floor:
            dropped += 1
            continue
        keep.append(row)
    if dropped:
        data["urls"] = keep
        data["updated_at"] = utc_now()
        _save_json(QUEUE_PATH, data)
        logger.info("Evicted %s queue row(s) below easy_score %s; depth=%s", dropped, floor, len(keep))
    return dropped


def chromium_fuel_count(*, min_easy: int | None = None) -> int:
    """Hosts Chromium can visit this hour without a new HTTP probe.

    Tarama sınırı YAKIT HEDEFINE bağlandı (canlı arıza 2026-10-14): sabit
    ``limit=400`` sayacı her zaman 500'lük ``FUEL_TARGET``'ın altında
    bırakıyordu → auto_runner her tur "yakıt ince" deyip dakikalarca gereksiz
    GitHub feed senkronu çekiyordu (kuyruk 1575 iken fuel=400/500 görünüyordu)
    ve [3/3] submit fazına süre kalmıyordu.
    """
    if min_easy is None:
        min_easy = int(getattr(config, "CHROMIUM_DIRECT_MIN", 65) or 65)
    scan_limit = max(600, int(chromium_fuel_target()) + 200)
    n = 0
    for row in pending_rows(limit=scan_limit, min_easy=int(min_easy)):
        if row.get("form_verified") or row.get("authorized_contact"):
            n += 1
    return n


def chromium_fuel_target() -> int:
    """Minimum ready hosts before discovery urgency eases.

    Tank hedefi operatörün istediği 500 seviyesinde standartlaştırıldı:
    floor*3 (saatlik ihtiyaç), QUEUE_REFILL_BELOW ve FUEL_TARGET'ın en büyüğü
    alınır — böylece kuyruk 500'ün altına düştüğünde discovery hiç beklemeden
    doldurma moduna geçer (refill-on-low / discovery-pipeline yakıt kontrolü).
    """
    import knowledge

    floor = int(getattr(config, "HOURLY_SUBMIT_FLOOR", 40) or 40)
    floor = min(floor, int(knowledge.hourly_cap()))
    refill = int(getattr(config, "QUEUE_REFILL_BELOW", 150) or 150)
    fuel_target = int(getattr(config, "FUEL_TARGET", 500) or 500)
    return max(floor * 3, refill, fuel_target)


def feed_eligible(url: str) -> bool:
    """Whether a public discovery feed row may enter the queue."""
    host = host_of(url)
    if not host or is_enterprise(url) or is_noise(url) or optout.is_url_opted_out(url):
        return False
    row = (_processed().get("domains") or {}).get(host)
    if not isinstance(row, dict):
        return True
    status = str(row.get("status") or "")
    if status == "retrying":
        return True
    if status in DEAD_QUEUE:
        return False
    if status.startswith("submitted") or status in TERMINAL:
        return False
    return True


def queue_depth() -> int:
    return len(_queue().get("urls") or [])


def ready_pool_size(leads: list[dict[str, Any]] | None = None) -> int:
    """Form-ready or high-score queued hosts the hourly 20 can actually shoot."""
    min_easy = int(getattr(config, "EASY_SCORE_MIN", 55) or 55)
    if leads is None:
        path = config.LEADS_PATH
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                payload = []
            leads = payload if isinstance(payload, list) else []
        else:
            leads = []
    seen: set[str] = set()
    n = 0
    for item in leads:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "")
        url = str(item.get("url") or "")
        host = host_of(url)
        if not host or host in seen:
            continue
        if status.startswith("submitted") or status in TERMINAL:
            continue
        if item.get("captcha_detected"):
            continue
        form_ok = bool((item.get("contact_form") or {}).get("found"))
        score = int(item.get("easy_score") or (85 if form_ok else 0))
        if form_ok and score >= min_easy:
            seen.add(host)
            n += 1
    for row in _queue().get("urls") or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "")
        host = host_of(url)
        if not host or host in seen or is_processed(url):
            continue
        if int(row.get("easy_score") or 0) >= int(getattr(config, "CHROMIUM_DIRECT_MIN", 65) or 65):
            seen.add(host)
            n += 1
    return n


def _hour_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")


def _http_state() -> dict[str, Any]:
    today = datetime.now(timezone.utc).date().isoformat()
    hour = _hour_key()
    data = _load_json(BUDGET_PATH, {"date": today, "count": 0, "hour": hour, "hour_count": 0})
    if data.get("date") != today:
        data = {"date": today, "count": 0, "hour": hour, "hour_count": 0}
    elif data.get("hour") != hour:
        data["hour"] = hour
        data["hour_count"] = 0
    return data


def http_caps() -> tuple[int, int]:
    daily = int(getattr(config, "DAILY_HTTP_PROBE_LIMIT", 500) or 500)
    hourly = int(getattr(config, "HOURLY_HTTP_PROBE_LIMIT", 22) or 22)
    return daily, hourly


def http_budget_parts() -> tuple[int, int, int, int]:
    """(daily_left, daily_cap, hourly_left, hourly_cap)."""
    daily_cap, hourly_cap = http_caps()
    data = _http_state()
    day_left = max(0, daily_cap - int(data.get("count") or 0))
    hour_left = max(0, hourly_cap - int(data.get("hour_count") or 0))
    return day_left, daily_cap, hour_left, hourly_cap


def http_budget_remaining(*, role: str = "pipeline") -> int:
    day_left, _, hour_left, _ = http_budget_parts()
    left = min(day_left, hour_left)
    if role == "discovery":
        reserve = int(getattr(config, "HTTP_RESERVE_FOR_PIPELINE", 20) or 0)
        return min(max(0, day_left - reserve), hour_left)
    return left


def http_budget_label() -> str:
    day_left, daily_cap, hour_left, hourly_cap = http_budget_parts()
    day_used = daily_cap - day_left
    hour_used = hourly_cap - hour_left
    return f"gün {day_used}/{daily_cap} saat {hour_used}/{hourly_cap}"


def seconds_until_next_utc_hour() -> int:
    now = datetime.now(timezone.utc)
    nxt = (now.replace(minute=0, second=0, microsecond=0)) + timedelta(hours=1)
    return max(90, int((nxt - now).total_seconds()))


def consume_http(n: int = 1, *, role: str = "pipeline") -> bool:
    if n < 1:
        return True
    if http_budget_remaining(role=role) < n:
        return False
    daily_cap, hourly_cap = http_caps()
    data = _http_state()
    used = int(data.get("count") or 0)
    hour_used = int(data.get("hour_count") or 0)
    if used + n > daily_cap or hour_used + n > hourly_cap:
        return False
    data["count"] = used + n
    data["hour_count"] = hour_used + n
    data["updated_at"] = utc_now()
    _save_json(BUDGET_PATH, data)
    return True
