"""GitHub Actions form-worker (2 aşamalı: hızlı async HTTP ön-eleme + Chromium/pipeline gönderim).

Oracle değişmezleri:
- Webchat / demo / SMTP onay / Telegram / teslimat motoru / DB > Oracle'da.
- Hızlı HTTP ön-eleme + form gönderimi > GitHub Actions (temiz ephemeral runner).

Akış:
1. feeds/ready_queue.json + feeds/shards içindeki TR-HARİÇ adayları toplar (host tekilleştirmeli).
2. Ön-eleme (httpx + BeautifulSoup): yalnızca 200 OK, gerçek açık <form> bulunan ve
   CAPTCHA'sız hedefleri seçer (ölü/formsuz/CAPTCHA'lı %82 çöp yükü göndericiye hiç girmez).
3. pipeline.py --submit --targets ... --leads worker_leads.json çalıştırır.
4. Sonuçlardan SUBMITTED lead'leri çıkarır -> results.json (Oracle ingest'e gider).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CAPTCHA_MARKERS = (
    "recaptcha",
    "hcaptcha",
    "cf-turnstile",
    "g-recaptcha",
    "challenges.cloudflare.com",
    "data-sitekey",
)
CONTACT_PATHS = ("", "/contact", "/contact-us", "/get-in-touch")


def _normalize_host(url_or_host: str) -> str:
    raw = (url_or_host or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw if raw.startswith(("http://", "https://")) else f"https://{raw}")
    host = (parsed.hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _contact_of(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    host = raw.split("/")[0]
    return f"https://{host}/contact"


def is_tr(url: str) -> bool:
    try:
        from core.premium_markets import is_turkey

        return bool(is_turkey(url))
    except Exception:
        host = _normalize_host(url)
        return host.endswith(".tr") or host.endswith(".com.tr")


def is_tr_source(source: str, profile: str = "") -> bool:
    source = (source or "").casefold()
    profile = (profile or "").casefold()
    return (
        source == "commoncrawl-tr"
        or source.startswith("commoncrawl-tr-")
        or profile == "tr"
    )


def load_targets(*, min_score: int, fallback_min_score: int, limit: int) -> list[str]:
    sources: list[list[dict]] = []
    feed = ROOT / "feeds" / "ready_queue.json"
    if feed.exists():
        try:
            data = json.loads(feed.read_text(encoding="utf-8"))
            src = data.get("urls") if isinstance(data, dict) else data
            sources.append([r for r in (src or []) if isinstance(r, dict)])
        except json.JSONDecodeError:
            pass
    shard_dir = ROOT / "feeds" / "shards"
    if shard_dir.exists():
        for pth in sorted(shard_dir.glob("*.json")):
            if is_tr_source(pth.stem):
                continue
            try:
                data = json.loads(pth.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and is_tr_source(
                str(data.get("source") or ""),
                str(data.get("profile") or ""),
            ):
                continue
            src = data.get("urls") if isinstance(data, dict) else data
            sources.append([r for r in (src or []) if isinstance(r, dict)])

    seen_hosts: set[str] = set()
    primary: list[tuple[int, str]] = []
    fallback: list[tuple[int, str]] = []
    for group in sources:
        for r in group:
            if is_tr_source(str(r.get("source") or ""), str(r.get("profile") or "")):
                continue
            url = _contact_of(str(r.get("url") or r.get("host") or ""))
            if not url or is_tr(url):
                continue
            host = _normalize_host(url)
            if not host or host in seen_hosts:
                continue
            score = int(r.get("easy_score") or 0)
            if score >= min_score:
                seen_hosts.add(host)
                primary.append((score, url))
            elif score >= fallback_min_score:
                seen_hosts.add(host)
                fallback.append((score, url))

    primary.sort(key=lambda t: -t[0])
    fallback.sort(key=lambda t: -t[0])
    combined = primary + fallback
    return [u for _s, u in combined[:limit]]


def _has_open_non_captcha_form(html: str) -> bool:
    if not html:
        return False
    low = html.lower()
    if "<form" not in low:
        return False
    if any(marker in low for marker in CAPTCHA_MARKERS):
        return False
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        for form in soup.find_all("form"):
            inputs = form.find_all(["input", "textarea"])
            text_like = [
                el
                for el in inputs
                if (el.name == "textarea")
                or (str(el.get("type") or "text").lower() in ("text", "email", "tel", ""))
            ]
            if len(text_like) >= 2:
                return True
        return False
    except Exception:
        return bool(re.search(r"<textarea\b", low))


async def _probe_one(client, sem: asyncio.Semaphore, url: str) -> tuple[str | None, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    candidates = [url]
    if origin:
        for path in CONTACT_PATHS:
            cand = urljoin(origin + "/", path.lstrip("/")) if path else origin + "/"
            if cand not in candidates:
                candidates.append(cand)

    async with sem:
        saw_captcha = False
        saw_form = False
        for cand in candidates[:3]:
            try:
                resp = await client.get(cand, timeout=6.0)
                if resp.status_code >= 400 or not resp.text:
                    continue
                if is_tr(str(resp.url)):
                    return None, "skipped_tr"
                low = resp.text.lower()
                if any(m in low for m in CAPTCHA_MARKERS):
                    saw_captcha = True
                    continue
                if "<form" in low:
                    saw_form = True
                    if _has_open_non_captcha_form(resp.text):
                        return str(resp.url), "ready"
            except Exception:
                continue
        if saw_captcha:
            return None, "skipped_captcha"
        if saw_form:
            return None, "skipped_no_open_form"
        return None, "skipped_unreachable"


async def prefilter_targets(candidates: list[str], target_limit: int, concurrency: int = 20) -> tuple[list[str], dict[str, int]]:
    import httpx

    stats: dict[str, int] = {
        "ready": 0,
        "skipped_unreachable": 0,
        "skipped_no_open_form": 0,
        "skipped_captcha": 0,
        "skipped_tr": 0,
    }
    if not candidates:
        return [], stats

    sem = asyncio.Semaphore(concurrency)
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
    ready: list[str] = []
    async with httpx.AsyncClient(headers=headers, follow_redirects=True, verify=True) as client:
        tasks = [_probe_one(client, sem, u) for u in candidates]
        for coro in asyncio.as_completed(tasks):
            best_url, status = await coro
            stats[status] = stats.get(status, 0) + 1
            if best_url:
                ready.append(best_url)
                if len(ready) >= target_limit:
                    break
    return ready[:target_limit], stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=120)
    ap.add_argument("--min-score", type=int, default=80)
    ap.add_argument("--fallback-min-score", type=int, default=60)
    ap.add_argument("--prefilter-mult", type=int, default=4, help="Temiz hedef bulmak için taranacak aday çarpanı")
    ap.add_argument("--no-prefilter", action="store_true")
    ap.add_argument("--targets-out", default="worker_targets.txt")
    ap.add_argument("--leads-out", default="worker_leads.json")
    ap.add_argument("--results-out", default="results.json")
    args = ap.parse_args()

    pool_limit = max(args.limit, args.limit * max(1, args.prefilter_mult))
    candidates = load_targets(
        min_score=args.min_score,
        fallback_min_score=args.fallback_min_score,
        limit=pool_limit,
    )
    print(f"[form-worker] loaded {len(candidates)} unique non-TR candidates")

    if args.no_prefilter or os.getenv("DISABLE_HTTP_PREFILTER") == "1":
        targets = candidates[: args.limit]
        prefilter_stats = {"skipped_prefilter": 0}
    else:
        targets, prefilter_stats = asyncio.run(prefilter_targets(candidates, args.limit))
        print(f"[form-worker] prefilter ready={len(targets)} stats={prefilter_stats}")

    if targets:
        Path(args.targets_out).write_text("\n".join(targets) + "\n", encoding="utf-8")
    else:
        Path(args.targets_out).write_text("", encoding="utf-8")
    print(f"[form-worker] {len(targets)} hedef -> {args.targets_out}")

    if not targets:
        Path(args.results_out).write_text(
            json.dumps(
                {"submitted": 0, "total": 0, "prefilter": prefilter_stats, "leads": []},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return 0

    cmd = [
        sys.executable,
        str(ROOT / "pipeline.py"),
        "--targets",
        args.targets_out,
        "--leads",
        args.leads_out,
        "--submit",
        "--min-score",
        str(min(args.min_score, args.fallback_min_score)),
        "--limit",
        str(min(args.limit, len(targets))),
    ]
    print("[form-worker] run:", " ".join(cmd))
    code = subprocess.call(cmd, cwd=str(ROOT))
    print(f"[form-worker] pipeline exit={code}")

    leads: list[dict] = []
    try:
        data = json.loads(Path(args.leads_out).read_text(encoding="utf-8"))
        if isinstance(data, list):
            leads = [r for r in data if isinstance(r, dict)]
    except Exception:
        leads = []

    submitted = [r for r in leads if str(r.get("status") or "") in ("submitted", "submitted_confirmed")]
    summary = {
        "submitted": len(submitted),
        "total": len(leads),
        "pipeline_exit": code,
        "prefilter": prefilter_stats,
        "leads": submitted,
    }
    Path(args.results_out).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[form-worker] submitted={len(submitted)} / total={len(leads)} -> {args.results_out}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
