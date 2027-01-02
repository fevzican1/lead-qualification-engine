"""Nirvana Oracle dispatch hub — GitHub cron gecikmesini kökten kesen orkestratör.

GitHub Actions cron'u best-effort'tur (yoğunlukta 15dk -> 20-45dk gecikebilir).
Oracle VM 7/24 açık olduğu için bu betik systemd timer ile her 1 saatte bir
çalışır ve DISPATCH_MATRIX'te süresi dolmuş TÜM GitHub modüllerini GitHub API
(workflow_dispatch) ile TAM zamanında tetikler. GitHub cron'ları yedek katman
olarak kalır; her workflow'un kendi concurrency kilidi çift çalışmayı önler.

- Token: GITHUB_DISPATCH_TOKEN > GH_TOKEN > GITHUB_TOKEN (Actions:write yetkili PAT).
- Branch: GITHUB_DISPATCH_REF > "main".
- Matris + kilit: her workflow için son başarılı dispatch zamanı state dosyasında;
  minimum aralık dolmadan tekrar tetiklenmez (GitHub cron ile çakışma olmaz).
- Dayanıklılık: 429/500/502/503/504 ve geçici ağ hatalarında jitter'lı backoff retry.
- Hata: token yok / kalıcı API hatası → Telegram'a sahibine GÜNDE EN FAZLA 1 uyarı.
- Oracle kotasına dokunmaz: api.github.com'a tik başına en fazla birkaç POST. Sıfır maliyet.
"""
from __future__ import annotations

import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = os.getenv("GITHUB_REPOSITORY", "fevzican1/lead-qualification-engine")
STATE = (
    Path(os.getenv("NIRVANA_STATE_DIR", "/opt/devsolve/nirvana/state"))
    / "dispatch_state.json"
)
ENV_PATH = Path(os.getenv("NIRVANA_ENV", "/opt/devsolve/.env"))
WARN_EVERY_S = 24 * 3600

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_DISPATCH_ATTEMPTS = 5
BASE_BACKOFF_S = 1.5
MAX_BACKOFF_S = 20.0

# Oracle'dan yönetilen tüm GitHub modülleri (workflow dosyası -> min aralık sn).
# GitHub cron'ları yedek olarak aynı ritimde çalışır — çakışma concurrency kilidiyle önlenir.
DISPATCH_MATRIX: dict[str, int] = {
    # --- yakıt ve teşhis omurgası (fleet) ---
    "discovery-pipeline.yml": 3600,          # her 1 saat: alt fleet'ları zincir halinde tetikler
    "nirvana-stealth-form.yml": 0,           # PASIF YEDEK: Oracle VM'de (nirvana-captcha.timer)
    "form-worker.yml": 0,                    # Ayrı timer yönetir (form-worker-dispatch.timer)
    "pipeline-watchdog.yml": 30 * 60,        # schedule-bekçisi: 30dk
    # --- on-beat analiz ve strateji (zincirli A→B→C) ---
    "payload_optimizer.yml": 40 * 60,        # payload optimizasyonu: 40dk
    "enterprise-feed.yml": 60 * 60,          # entegrasyon feed üretimi: 1 saat
    "nirvana-heavy.yml": 2 * 3600,           # A→B→C zinciri: 2 saat
    # --- kanıt ve satış pivotu (günlük) ---
    "nirvana-proof.yml": 24 * 3600,          # kanıt kartı üretimi: günlük
    "keepalive.yml": 24 * 3600,              # 60-gün pasifleşme kapısı: günlük
    "nirvana-strategy.yml": 24 * 3600,       # strateji pivotu: günlük
    "nirvana-meta.yml": 24 * 3600,           # meta orkestratör: günlük
    "oracle-diagnose.yml": 12 * 3600,        # oracle sağlık taraması: 12 saat
    # --- discovery alt-fleet'ı — STAGGERED: her CDX dilimi 3-4 saatte bir ---
    "discover.yml": 4 * 3600,                # discover-cc-longtail fleet: 4 saat
    "discover-cc-eu.yml": 3 * 3600,          # CDX EU shard fleet: 3 saat
    "discover-cc-global.yml": 3 * 3600 + 1800,  # CDX global shard fleet: 3.5 saat
    "discover-cc-platform.yml": 4 * 3600,    # CDX platform shard fleet: 4 saat
    "discover-tranco-sitemap.yml": 4 * 3600, # tranco sitemap harvest: 4 saat
    "discovery-watchdog.yml": 30 * 60,       # discovery fleet tazelik bekçisi: 30dk
    # zincir parçaları (discovery-pipeline içinde çağrılan)
    "harvest-shard.yml": 0,
    "publish-feed.yml": 0,
    "refill-on-low.yml": 0,
}


def _read_env() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if "=" in stripped and not stripped.startswith("#"):
                key, _, val = stripped.partition("=")
                out[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _env_get(key: str, default: str = "") -> str:
    val = (os.getenv(key) or "").strip()
    if val and val.lower() != "null":
        return val
    env = _read_env()
    val = (env.get(key) or "").strip()
    if val and val.lower() != "null":
        return val
    return default


def _token() -> str:
    for key in ("GITHUB_DISPATCH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        val = (os.getenv(key) or "").strip()
        if val and val.lower() != "null":
            return val
    env = _read_env()
    for key in ("GITHUB_DISPATCH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        val = (env.get(key) or "").strip()
        if val and val.lower() != "null":
            return val
    return ""


def _dispatch_ref() -> str:
    return _env_get("GITHUB_DISPATCH_REF", "main") or "main"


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
    token = _env_get("TELEGRAM_NOTIFY_BOT_TOKEN") or _env_get("TELEGRAM_BOT_TOKEN")
    chat = _env_get("TELEGRAM_NOTIFY_CHAT_ID") or _env_get("TELEGRAM_OWNER_CHAT_ID")
    if not token or not chat:
        return
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps({"chat_id": chat, "text": msg}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=8):
            pass
    except OSError:
        pass


def _retry_delay(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            ra = float(retry_after.strip())
            if ra > 0:
                return min(ra, MAX_BACKOFF_S)
        except ValueError:
            pass
    exp = min(MAX_BACKOFF_S, BASE_BACKOFF_S * (2 ** (attempt - 1)))
    return exp + random.uniform(0.0, 0.75)


def _dispatch_one(workflow: str, token: str, ref: str | None = None) -> dict[str, object]:
    target_ref = (ref or _dispatch_ref()).strip() or "main"
    repo = _env_get("GITHUB_REPOSITORY", REPO)
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    payload = json.dumps({"ref": target_ref}).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "nirvana-dispatch-hub",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    last_exc: Exception | None = None
    for attempt in range(1, MAX_DISPATCH_ATTEMPTS + 1):
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                return {
                    "status": resp.status,
                    "ref": target_ref,
                    "attempts": attempt,
                }
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore").strip()[:160]
            except OSError:
                pass
            if exc.code in RETRYABLE_STATUS and attempt < MAX_DISPATCH_ATTEMPTS:
                last_exc = RuntimeError(f"HTTP {exc.code}: {body or exc.reason}")
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                time.sleep(_retry_delay(attempt, retry_after))
                continue
            raise RuntimeError(f"HTTP {exc.code}: {body or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < MAX_DISPATCH_ATTEMPTS:
                time.sleep(_retry_delay(attempt))
                continue
            raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"dispatch_failed: {workflow}")


def run_hub(*, force: bool = False) -> dict[str, object]:
    now = time.time()
    state = _load_state()
    last_warn = float(state.get("last_warn", 0) or 0)
    dispatched: list[str] = []
    skipped = 0
    failed: dict[str, str] = {}

    token = _token()
    ref = _dispatch_ref()
    if not token:
        failed["__token__"] = (
            "no_token — GITHUB_DISPATCH_TOKEN (Actions:write PAT) eklenmeli"
        )
    else:
        for workflow, min_gap in DISPATCH_MATRIX.items():
            if min_gap == 0:
                continue
            record = state.get(workflow) if isinstance(state.get(workflow), dict) else {}
            last_ok = float((record or {}).get("last_ok", 0) or 0)
            if not force and now - last_ok < min_gap:
                skipped += 1
                continue
            try:
                res = _dispatch_one(workflow, token, ref=ref)
                state[workflow] = {
                    "last_ok": now,
                    "status": res.get("status"),
                    "ref": res.get("ref"),
                    "attempts": res.get("attempts"),
                }
                dispatched.append(workflow)
            except Exception as exc:  # noqa: BLE001 — tek hata tüm hub'ı bozmaz
                err_msg = str(exc)[:160]
                failed[workflow] = err_msg
                rec = dict(record or {})
                rec["last_error"] = err_msg
                rec["last_error_at"] = now
                state[workflow] = rec

    state["last_run"] = now
    if failed and now - last_warn > WARN_EVERY_S:
        state["last_warn"] = now
        _save_state(state)
        detail = "; ".join(f"{k}: {v}" for k, v in failed.items())[:350]
        _telegram(f"⚠️ Nirvana dispatch hub uyarısı: {detail}")
    else:
        _save_state(state)

    return {
        "dispatched": dispatched,
        "skipped": skipped,
        "failed": failed,
        "ref": ref,
    }


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    force = "--force" in args
    result = run_hub(force=force)
    print(json.dumps(result, ensure_ascii=False))
    # Token yoksa veya tüm denemeler başarısızsa non-zero dön.
    if "__token__" in result["failed"]:
        return 1
    if result["failed"] and not result["dispatched"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
