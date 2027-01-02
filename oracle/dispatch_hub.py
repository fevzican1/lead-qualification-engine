"""Nirvana Oracle dispatch hub — GitHub cron gecikmesini kökten kesen orkestratör.

GitHub Actions cron'u best-effort'tur (yoğunlukta 15dk -> 20-45dk gecikebilir).
Oracle VM 7/24 açık olduğu için bu betik systemd timer ile her 1 saatte bir
çalışır ve DISPATCH_MATRIX'te süresi dolmuş TÜM GitHub modüllerini GitHub API
(workflow_dispatch) ile TAM zamanında tetikler. GitHub cron'ları yedek katman
olarak kalır; her workflow'un kendi concurrency kilidi çift çalışmayı önler.

- Token: GITHUB_DISPATCH_TOKEN > GH_TOKEN > GITHUB_TOKEN (Actions:write yetkili PAT).
- Matris + kilit: her workflow için son başarılı dispatch zamanı state dosyasında;
  minimum aralık dolmadan tekrar tetiklenmez (GitHub cron ile çakışma olmaz).
- Hata: token yok / API hatası → Telegram'a sahibine GÜNDE EN FAZLA 1 uyarı.
- Oracle kotasına dokunmaz: api.github.com'a tik başına en fazla 1-2 POST. Sıfır maliyet.
"""
from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = os.getenv("GITHUB_REPOSITORY", "fevzican1/lead-qualification-engine")
STATE = (Path(os.getenv("NIRVANA_STATE_DIR", "/opt/devsolve/nirvana/state"))
         / "dispatch_state.json")
ENV_PATH = Path(os.getenv("NIRVANA_ENV", "/opt/devsolve/.env"))
WARN_EVERY_S = 24 * 3600
DISPATCH_MAX_ATTEMPTS = 5
TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}

# Oracle'dan yönetilen tüm GitHub modülleri (workflow dosyası -> min aralık sn).
# GitHub cron'ları yedek olarak aynı ritimde çalışır — çakışma concurrency kilidiyle önlenir.
DISPATCH_MATRIX: dict[str, int] = {
    # --- yakıt ve teşhis omurgası (fleet) ---
    "discovery-pipeline.yml": 3600,          # her 1 saat: alt fleet'ları (discover-cc-*,
                                             # harvest-shard, publish-feed, refill-on-low)
                                             # zincir halinde tetikler
    "nirvana-stealth-form.yml": 0,            # PASIF YEDEK: Lane O/V Oracle VM'de
                                              # (nirvana-captcha.timer). Manuel
                                              # workflow_dispatch disinda dispatch YOK.
    "pipeline-watchdog.yml": 30 * 60,        # schedule-bekçisi: 30dk
    # --- on-beat analiz ve strateji (zincirli A→B→C) ---
    "payload_optimizer.yml": 40 * 60,        # payload optimizasyonu: 40dk
    "enterprise-feed.yml": 60 * 60,          # entegrasyon feed üretimi: 1 saat
    "nirvana-heavy.yml": 2 * 3600,           # A→B→C zinciri: 2 saat
    # --- kanıt ve satış pivotu (günlük) ---
    "nirvana-proof.yml": 24 * 3600,          # kanıt kartı üretimi: günlük
    "keepalive.yml": 24 * 3600,              # 60-gün pasifleşme kapısı: günlük
                                             # (guard kendi penceresini ölçer; commit
                                             #  yalnızca 20-40 gün dolunca atılır)
    "nirvana-strategy.yml": 24 * 3600,       # strateji pivotu: günlük
    "nirvana-meta.yml": 24 * 3600,           # meta orkestratör: günlük
    "oracle-diagnose.yml": 12 * 3600,        # oracle sağlık taraması: 12 saat
    # --- discovery alt-fleet'ı — STAGGERED: her CDX dilimi 3-4 saatte bir ---
    # Fleet'ler sakin ritimlerde: 3 / 3.5 / 4 saat. Aynı dakikada üst üste
    # tetiklenme, cascade ve runner kuyruk yığını olmaz; her filo sırası
    # geldiğinde dakikalarca çalışıp verimli harvest yapar.
    "discover.yml": 4 * 3600,                # discover-cc-longtail fleet: 4 saat
    "discover-cc-eu.yml": 3 * 3600,          # CDX EU shard fleet: 3 saat
    "discover-cc-global.yml": 3 * 3600 + 1800,  # CDX global shard fleet: 3.5 saat
    "discover-cc-platform.yml": 4 * 3600,    # CDX platform shard fleet: 4 saat
    "discover-tranco-sitemap.yml": 4 * 3600, # tranco sitemap harvest: 4 saat
    "discovery-watchdog.yml": 30 * 60,       # discovery fleet tazelik bekçisi: 30dk
    # zincir parçaları (discovery-pipeline içinde çağrılan);
    # ayrıca pasif kalmamak için burada listelenir, min_gap boş
    # bırakılarak hiç dispatch yapılmaz, active edilip pasif kalma
    # riski ortadan kalkar.
    "harvest-shard.yml": 0,                  # zincir parçası (discovery-pipeline çağrısı)
    "publish-feed.yml": 0,                   # zincir parçası (discovery alt-completion)
    "refill-on-low.yml": 0,                  # zincir parçası (yakıt düşünce)
}


def _read_env() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, _, val = line.partition("=")
                out[key.strip()] = val.strip()
    except OSError:
        pass
    return out


def _token() -> str:
    for key in ("GITHUB_DISPATCH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        val = (os.getenv(key) or "").strip()
        if val and val != "null":
            return val
    return _read_env().get("GITHUB_DISPATCH_TOKEN", "").strip()


def _load_state() -> dict[str, object]:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict[str, object]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE)


def _telegram(msg: str) -> None:
    """Ops kanalına uyarı — hata asla timer'ı bozmaz."""
    env = _read_env()
    token = env.get("TELEGRAM_NOTIFY_BOT_TOKEN") or env.get("TELEGRAM_BOT_TOKEN") or ""
    chat = env.get("TELEGRAM_NOTIFY_CHAT_ID") or env.get("TELEGRAM_OWNER_CHAT_ID") or ""
    if not token or not chat:
        return
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps({"chat_id": chat, "text": msg}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=8)
    except OSError:
        pass


def _dispatch_one(workflow: str, token: str) -> dict[str, object]:
    ref = (os.getenv("GITHUB_DISPATCH_REF") or "main").strip()
    if not ref:
        raise ValueError("GITHUB_DISPATCH_REF must not be empty")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/actions/workflows/{workflow}/dispatches",
        data=json.dumps({"ref": ref}).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json",
                 "Accept": "application/vnd.github+json",
                 "User-Agent": "nirvana-dispatch-hub",
                 "X-GitHub-Api-Version": "2022-11-28"},
        method="POST")
    for attempt in range(DISPATCH_MAX_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return {"status": resp.status}
        except urllib.error.HTTPError as exc:
            if exc.code not in TRANSIENT_HTTP_STATUSES or attempt == DISPATCH_MAX_ATTEMPTS - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            if attempt == DISPATCH_MAX_ATTEMPTS - 1:
                raise
        time.sleep(min(2**attempt, 8) + random.uniform(0, 0.5))
    raise RuntimeError(f"GitHub dispatch failed after {DISPATCH_MAX_ATTEMPTS} attempts")


def run_hub(*, force: bool = False) -> dict[str, object]:
    now = time.time()
    state = _load_state()
    last_warn = float(state.get("last_warn", 0) or 0)
    dispatched: list[str] = []
    skipped = 0
    failed: dict[str, str] = {}

    token = _token()
    if not token:
        failed["__token__"] = ("no_token — GH_DISPATCH_TOKEN secret'ı "
                               "(Actions:write PAT) eklenmeli")
    else:
        for workflow, min_gap in DISPATCH_MATRIX.items():
            # min_gap == 0 olanlar zincir parçalarıdır (harvest-shard,
            # publish-feed, refill-on-low) — discovery-pipeline tarafından
            # içten çağrılır, hub tarafından ayrıca dispatch edilmez
            # (ancak pasif kalmamak için burada listelenir ve active'dir).
            if min_gap == 0:
                continue
            record = state.get(workflow) if isinstance(state.get(workflow), dict) else {}
            last_ok = float((record or {}).get("last_ok", 0) or 0)
            if not force and now - last_ok < min_gap:
                skipped += 1
                continue
            try:
                res = _dispatch_one(workflow, token)
                state[workflow] = {"last_ok": now, "status": res.get("status")}
                dispatched.append(workflow)
            except Exception as exc:  # noqa: BLE001 — tek hata tüm hub'ı bozmaz
                failed[workflow] = str(exc)[:120]
                rec = dict(record or {})
                rec["last_error"] = str(exc)[:120]
                rec["last_error_at"] = now
                state[workflow] = rec

    state["last_run"] = now
    _save_state(state)

    if failed and now - last_warn > WARN_EVERY_S:
        state["last_warn"] = now
        _save_state(state)
        detail = "; ".join(f"{k}: {v}" for k, v in failed.items())[:300]
        _telegram(f"⚠️ Nirvana dispatch hub uyarısı: {detail}")

    return {"dispatched": dispatched, "skipped": skipped,
            "failed": failed, "managed": len(DISPATCH_MATRIX)}


if __name__ == "__main__":
    print(json.dumps(run_hub(), ensure_ascii=False, default=str))
