"""GitHub Actions form-worker (Oracle dışı Chromium form-gönderim şeridi).

Oracle değişmezleri:
  * Webchat / demo / SMTP onay / Telegram / teslimat motoru / DB > Oracle'da.
  * Chromium form GÖNDERİMİ + ağır tarama > GitHub Actions (temiz ephemeral runner).

Bu betik GitHub runner'ında çalışır:
  1. feeds/ready_queue.json + shards içindeki TR-HARİÇ (premium) adayları toplar.
  2. targets.txt üretir.
  3. pipeline.py --submit --targets ... --leads worker_leads.json çalıştırır.
  4. Sonuçlardan SUBMITTED lead'leri çıkarır -> results.json (Oracle ingest'e gider).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _contact_of(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith("http"):
        return raw
    host = raw.split("/")[0]
    return f"https://{host}/contact"


def is_tr(url: str) -> bool:
    try:
        from core.premium_markets import is_turkey
        return bool(is_turkey(url))
    except Exception:
        host = (url or "").replace("https://", "").replace("http://", "").split("/")[0]
        return host.endswith(".tr")


def is_tr_source(source: str, profile: str = "") -> bool:
    source = (source or "").casefold()
    profile = (profile or "").casefold()
    return (
        source == "commoncrawl-tr"
        or source.startswith("commoncrawl-tr-")
        or profile == "tr"
    )


def load_targets(*, min_score: int, limit: int) -> list[str]:
    rows: list[dict] = []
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

    seen: set[str] = set()
    ranked: list[tuple[int, str]] = []
    for group in sources:
        for r in group:
            if is_tr_source(str(r.get("source") or ""), str(r.get("profile") or "")):
                continue
            url = _contact_of(str(r.get("url") or r.get("host") or ""))
            if not url:
                continue
            score = int(r.get("easy_score") or 0)
            if score < min_score:
                continue
            if is_tr(url):
                continue
            key = url.rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            ranked.append((score, url))
    ranked.sort(key=lambda t: -t[0])
    return [u for _s, u in ranked[:limit]]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--min-score", type=int, default=80)
    ap.add_argument("--targets-out", default="worker_targets.txt")
    ap.add_argument("--leads-out", default="worker_leads.json")
    ap.add_argument("--results-out", default="results.json")
    args = ap.parse_args()

    targets = load_targets(min_score=args.min_score, limit=args.limit)
    if targets:
        Path(args.targets_out).write_text("\n".join(targets) + "\n", encoding="utf-8")
    else:
        Path(args.targets_out).write_text("", encoding="utf-8")
    print(f"[form-worker] {len(targets)} hedef -> {args.targets_out}")

    if not targets:
        Path(args.results_out).write_text(json.dumps(
            {"submitted": 0, "total": 0, "leads": []}), encoding="utf-8")
        return 0

    cmd = [
        sys.executable, str(ROOT / "pipeline.py"),
        "--targets", args.targets_out,
        "--leads", args.leads_out,
        "--submit",
        "--min-score", str(args.min_score),
        "--limit", str(min(args.limit, len(targets))),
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
        "leads": submitted,
    }
    Path(args.results_out).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[form-worker] submitted={len(submitted)} / total={len(leads)} -> {args.results_out}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())