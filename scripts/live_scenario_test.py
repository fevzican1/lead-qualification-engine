"""CANLI SENARYO TESTİ — gerçek .env, gerçek servisler, gerçek 5.000 EUR Payoneer linki,
imzalı e-posta ONAYLA/İADE kapısı, yangın tetikleyicileri, opt-in 7 günlük önizleme kilidi,
TR engeli ve nitelik/dönüşüm kalite denetimi.

Fazlar:
  prepare  : Adım 0-4 (Payoneer gerçek HTTP + OUTBOUND_EXCLUDE_REGION=TR + HTTP-first
             bağımlılıkları -> canlı GET + gerçek SSL/güvenlik/form/tracking/asset ölçümü ->
             100 kota + X/Y izolasyon -> dinamik kayıp/ROI -> diagnostic/HMAC ->
             webchat/demo HTML & tıklanabilir ödeme butonu & profesyonel link sunumu &
             NDA/SLA/İade Garantili SLA/Fatura/SHA/Salt Okunur -> ikna & hız kalite denetimi ->
             opt-in 7 günlük önizleme kontrolü -> follow-up -> opsiyonel servis sağlığı ->
             gerçek imzalı ONAYLA/İADE e-postası gönderimi ->
             fulfillment_ready=False iken delivery_worker BAŞLAMADI kanıtı).
             Sonunda DURUR; patronun e-postadaki imzalı ONAYLA linkine tıklaması beklenir.
  resume   : Adım 6-8 (e-posta onayı sonrası: otonom kuyruk tetikleme -> 4 servis +
             P0/P1/P2 aksiyon odaklı nitelikli final rapor -> kendini güncelleme / co-branding ->
             30 günlük yaşam döngüsü [7. gün kilidi, 25-27. gün uyarı, pasif mod, reaktivasyon,
             dönen müşteri] -> imzalı e-posta İADE durdurma -> izole self-healing canlı
             kurtarma [SIGKILL] -> temizlik).
  cleanup  : Sadece test tenant/oturum/kayıtlarını siler (gerçek müşteri akışına dokunmaz).
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from nirvana.registry import state_path  # noqa: E402

STATE_DIR = config.ROOT / "nirvana" / "state"
CTX_PATH = STATE_DIR / "live_scenario_ctx.json"
REPORT_PATH = STATE_DIR / "live_scenario_report.json"

STEPS: list[dict[str, Any]] = []
QUALITY_CHECKS: dict[str, dict[str, Any]] = {}
TEST_CHAT_ID = 990000001
DEFAULT_TEST_DOMAIN = os.getenv("LIVE_TEST_DOMAIN", "example.com").strip()
DEFAULT_REVENUE_EUR = float(os.getenv("LIVE_TEST_REVENUE_EUR", "22000"))
CORE_SERVICES = ("infra-sweep", "contact-audit", "renewal-monitor", "vla-audit")

# Not: Opt-in 7 günlük önizleme metinleri meşru olduğu için "ücretsiz deneme" yerine
# süresiz/bedava/indirim/escrow/placeholder ifadeleri yasaklıdır.
BAD_PHRASES = (
    "escrow",
    "indirim",
    "discount",
    "pazarlık",
    "pazarlik",
    "süresiz ücretsiz",
    "suresiz ucretsiz",
    "free forever",
    "ücretsiz devam",
    "ucretsiz devam",
    "[tbd]",
    "[insert",
    "lorem ipsum",
)
SECURITY_HEADERS = (
    "strict-transport-security",
    "content-security-policy",
    "x-content-type-options",
    "x-frame-options",
)
CAPTCHA_MARKERS = ("recaptcha", "hcaptcha", "cf-turnstile", "g-recaptcha", "challenges.cloudflare")


def _tg_backup(text: str) -> None:
    """Telegram istege bagli yedek bildirim — daemon thread; floodwait akisi bloklamaz."""
    try:
        import owner_notify as _onb

        def _run() -> None:
            try:
                _onb.send(text, high_priority=False)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_run, name="live-tg-backup", daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


def _qcheck(name: str, passed: bool, detail: str, weight: int = 10) -> None:
    QUALITY_CHECKS[name] = {"ok": bool(passed), "weight": int(weight), "detail": detail}
    tag = "PASS" if passed else "WARN"
    print(f"[QUAL-{tag}] {name}: {detail}")


def _quality_score() -> dict[str, Any]:
    total_w = sum(v["weight"] for v in QUALITY_CHECKS.values()) or 1
    earned_w = sum(v["weight"] for v in QUALITY_CHECKS.values() if v["ok"])
    return {
        "score": round(100.0 * earned_w / total_w, 1),
        "passed": sum(1 for v in QUALITY_CHECKS.values() if v["ok"]),
        "total": len(QUALITY_CHECKS),
        "checks": QUALITY_CHECKS,
    }


def _ok(step: str, detail: str = "", **ex: Any) -> None:
    STEPS.append({"step": step, "ok": True, "detail": detail, **ex})
    print(f"[OK ] {step}: {detail}")


def _bad(step: str, detail: str, **ex: Any) -> None:
    STEPS.append({"step": step, "ok": False, "detail": detail, **ex})
    print(f"[FAIL] {step}: {detail}")


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_state(name: str, data: Any) -> None:
    p = state_path(name)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    tmp.replace(p)


def _read_state(name: str, default: Any = None) -> Any:
    try:
        return json.loads(state_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _load_ctx() -> dict[str, Any]:
    return _load_json(CTX_PATH, {}) or {}


def _check_ssl_expiry_days(hostname: str) -> int | None:
    """Gerçek TLS sertifika kalan gün sayısını ölçer (hata halinde None)."""
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((hostname, 443), timeout=6.0) as sock:
            with ctx.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
        not_after = cert.get("notAfter") if cert else None
        if not not_after:
            return None
        exp = datetime.datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=datetime.timezone.utc
        )
        return int((exp - datetime.datetime.now(datetime.timezone.utc)).total_seconds() // 86400)
    except Exception:
        return None


def _measure_live_site(domain: str, max_assets: int = 6) -> tuple[bytes, dict[str, Any]]:
    """Gerçek GET + SSL + güvenlik başlıkları + form/CAPTCHA/tracking + alt kaynak ölçümü."""
    import httpx

    target = domain if domain.startswith(("http://", "https://")) else f"https://{domain}/"
    hostname = urlparse(target).hostname or domain
    slow_threshold_ms = 800
    slow_count = 0
    bad_count = 0
    asset_samples: list[dict[str, Any]] = []

    with httpx.Client(timeout=15.0, follow_redirects=True) as cli:
        t0 = time.monotonic()
        root_resp = cli.get(target)
        dom_ms = int((time.monotonic() - t0) * 1000)
        if dom_ms >= slow_threshold_ms:
            slow_count += 1
        if root_resp.status_code >= 400:
            bad_count += 1
        html_text = root_resp.text or ""
        low_html = html_text.lower()
        raw = root_resp.content[:30000]

        resp_hdrs = {k.lower(): v for k, v in root_resp.headers.items()}
        missing_sec_headers = [h for h in SECURITY_HEADERS if h not in resp_hdrs]
        form_count = len(re.findall(r"<form\b", low_html))
        has_captcha = any(m in low_html for m in CAPTCHA_MARKERS)
        tracking_found = {
            "ga4_gtag": ("gtag(" in low_html or "googletagmanager.com/gtag/js" in low_html),
            "gtm": "googletagmanager.com/gtm.js" in low_html,
            "meta_pixel": ("connect.facebook.net" in low_html or "fbq(" in low_html),
        }

        urls = re.findall(r'(?:href|src)=["\']([^"\']+)["\']', html_text, flags=re.IGNORECASE)
        checked: set[str] = set()
        for raw_url in urls:
            if len(asset_samples) >= max_assets:
                break
            if raw_url.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
                continue
            full = urljoin(str(root_resp.url), raw_url)
            if urlparse(full).scheme not in ("http", "https") or full in checked:
                continue
            checked.add(full)
            try:
                ta = time.monotonic()
                ar = cli.get(full, timeout=8.0)
                ams = int((time.monotonic() - ta) * 1000)
                status = ar.status_code
                if ams >= slow_threshold_ms:
                    slow_count += 1
                if status >= 400:
                    bad_count += 1
                asset_samples.append({"url": full, "status": status, "ms": ams})
            except Exception as exc:
                bad_count += 1
                asset_samples.append({"url": full, "status": f"err:{type(exc).__name__}", "ms": -1})

    ssl_days_left = _check_ssl_expiry_days(hostname)
    triggers = {
        "ssl_days_left": ssl_days_left,
        "ssl_expiring_or_invalid": ssl_days_left is None or ssl_days_left < 21,
        "missing_security_headers": missing_sec_headers,
        "form_count": form_count,
        "has_captcha": has_captcha,
        "tracking_found": tracking_found,
        "tracking_missing_all": not any(tracking_found.values()),
    }

    metrics = {
        "dom_ms": dom_ms,
        "slow_count": slow_count,
        "bad_count": bad_count,
        "root_status": root_resp.status_code,
        "assets_checked": len(asset_samples),
        "asset_samples": asset_samples,
        "triggers": triggers,
    }
    return raw, metrics


def _probe_optional_services() -> dict[str, Any]:
    """n8n / Documenso / proxy .env'de tanımlıysa canlı sağlık kontrolü yap."""
    import httpx

    targets = {
        "n8n": getattr(config, "N8N_BASE_URL", "") or os.getenv("N8N_BASE_URL", ""),
        "documenso": getattr(config, "DOCUMENSO_BASE_URL", "") or os.getenv("DOCUMENSO_BASE_URL", ""),
        "proxy": getattr(config, "PROXY_HEALTH_URL", "") or os.getenv("PROXY_HEALTH_URL", ""),
    }
    results: dict[str, Any] = {}
    with httpx.Client(timeout=8.0, follow_redirects=False) as cli:
        for name, url in targets.items():
            url = str(url or "").strip()
            if not url:
                results[name] = {"configured": False, "status": "not_configured"}
                continue
            try:
                r = cli.get(url)
                results[name] = {
                    "configured": True,
                    "status": r.status_code,
                    "ok": r.status_code < 500,
                }
            except Exception as exc:
                results[name] = {
                    "configured": True,
                    "status": f"err:{type(exc).__name__}",
                    "ok": False,
                }
    return results


def _has_bad_phrase(text: str) -> str | None:
    low = (text or "").lower()
    for phrase in BAD_PHRASES:
        if phrase in low:
            return phrase
    return None


def _has_calm_authority_tone(text: str) -> bool:
    """Baskıcı/spam ünlem patlaması (!! veya !!!) ve yasaklı ifadeler olmamalı."""
    if "!!" in (text or ""):
        return False
    return _has_bad_phrase(text) is None


# --------------------------------------------------------------------------- #
# Hazırlık: Adım 0-4 (imzalı e-posta onayı gönderir ve DURUR)
# --------------------------------------------------------------------------- #
def cmd_prepare(domain: str, domain_y: str, revenue_eur: float) -> int:
    import httpx
    from nirvana import b2b_orchestrator as _orch_mod
    from nirvana import delivery_worker as _dw
    from nirvana import financial_loss_engine as _fl
    from nirvana import payment as _pay
    from nirvana import proof_card as _pc
    import owner_email as _oe
    import telegram_sessions as _ts
    from nirvana.quota_gate import DAILY_PRECISION_TARGET_LIMIT, daily_count

    ts_tag = time.strftime("%Y%m%d%H%M%S", time.gmtime())
    tid_x = f"tenant_live_x_{ts_tag}"
    tid_y = f"tenant_live_y_{ts_tag}"
    orch = _orch_mod.orchestrator()

    # --- 0) Gerçek sabit 5.000 EUR Payoneer linki + TR engeli + HTTP-first hazır mı? ---
    try:
        link = str(_pay.payment_link()).strip()
        env_link = str(config.PAYONEER_PAYMENT_URL).strip()
        assert link and link == env_link, "config linki .env ile ayni degil"
        assert "payoneer" in link.lower(), f"payoneer linki degil: {link}"
        assert _pay.retainer_amount() == 5000 and _pay.retainer_currency() == "EUR"
        with httpx.Client(timeout=15.0, follow_redirects=False) as cli:
            http_status = cli.get(link).status_code
        assert http_status in (200, 301, 302, 303, 307, 308), f"Payoneer HTTP gecersiz: {http_status}"

        exclude_region = (
            os.getenv("OUTBOUND_EXCLUDE_REGION")
            or str(getattr(config, "OUTBOUND_EXCLUDE_REGION", ""))
        ).strip().upper()
        tr_ok = "TR" in [x.strip() for x in exclude_region.split(",") if x.strip()]
        _qcheck(
            "outbound_exclude_tr_enforced",
            tr_ok,
            f"OUTBOUND_EXCLUDE_REGION={exclude_region or 'BOS'}",
            weight=8,
        )

        # HTTP-first pipeline bağımlılıkları
        bs4_ok = False
        try:
            import bs4  # noqa: F401
            bs4_ok = True
        except Exception:
            pass
        _qcheck(
            "http_first_pipeline_deps",
            bs4_ok,
            f"httpx=OK, beautifulsoup4={'OK' if bs4_ok else 'EKSIK'}",
            weight=5,
        )

        _qcheck(
            "payoneer_live_5000_eur",
            True,
            f"Sabit 5.000 EUR link .env ile birebir aynı (HTTP {http_status})",
            weight=12,
        )
        _ok(
            "0_payoneer_link",
            f"5000 EUR sabit link .env ile ayni; gercek HTTP={http_status}; TR_engel={tr_ok}; bs4={bs4_ok}",
            link_host=urlparse(link).netloc,
            http_status=http_status,
            outbound_exclude_region=exclude_region,
            bs4_installed=bs4_ok,
        )
    except Exception as exc:
        _bad("0_payoneer_link", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 1) Gerçek sinyal algılama, yangın tetikleyicileri, 100 kota, X/Y izolasyonu ---
    try:
        raw_x, metrics_x = _measure_live_site(domain)
        raw_y, metrics_y = _measure_live_site(domain_y)
        assert len(raw_x) > 200 and len(raw_y) > 200, "gercek sayfa icerigi bos"

        r1x = orch.stage1_signal(tid_x, f"https://{domain}/", raw_x, domain, metrics_x)
        r1y = orch.stage1_signal(tid_y, f"https://{domain_y}/", raw_y, domain_y, metrics_y)
        assert r1x.get("ok") and r1y.get("ok"), (r1x, r1y)

        sha_x = str(r1x.get("sha256") or r1x.get("evidence_sha256") or "")
        sha_y = str(r1y.get("sha256") or r1y.get("evidence_sha256") or "")
        assert sha_x and sha_y and sha_x != sha_y, (sha_x, sha_y)

        assert DAILY_PRECISION_TARGET_LIMIT == 100, DAILY_PRECISION_TARGET_LIMIT
        used_before = int(daily_count(tid_x))
        r2x = orch.stage2_quota(tid_x, 1)
        assert r2x.get("ok"), r2x
        assert int(daily_count(tid_x)) == used_before + 1
        assert int(daily_count(tid_y)) == 0, "X kotasi Y'ye karisti"

        trig_x = metrics_x.get("triggers") or {}
        _qcheck(
            "tenant_isolation_and_real_sha",
            True,
            f"X ve Y gerçek GET içerikleri farklı SHA-256 üretti; kota izole (X={int(daily_count(tid_x))}, Y=0)",
            weight=12,
        )
        _qcheck(
            "fire_trigger_telemetry_real",
            "ssl_days_left" in trig_x and "missing_security_headers" in trig_x,
            f"ssl_days={trig_x.get('ssl_days_left')}, eksik_hdr={len(trig_x.get('missing_security_headers') or [])}, "
            f"forms={trig_x.get('form_count')}, captcha={trig_x.get('has_captcha')}",
            weight=8,
        )
        _ok(
            "1_signal_quota_isolation",
            f"gercek GET X={len(raw_x)}B dom={metrics_x['dom_ms']}ms slow={metrics_x['slow_count']} "
            f"bad={metrics_x['bad_count']} assets={metrics_x['assets_checked']} "
            f"ssl_days={trig_x.get('ssl_days_left')}; "
            f"kota=100; X={int(daily_count(tid_x))} Y={int(daily_count(tid_y))}",
            tenant_x=tid_x,
            tenant_y=tid_y,
            domain_x=domain,
            domain_y=domain_y,
            metrics_x=metrics_x,
            metrics_y=metrics_y,
            sha_x=sha_x,
            sha_y=sha_y,
        )
    except Exception as exc:
        _bad("1_signal_quota_isolation", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 2) Gerçek teknik kanıt + dinamik kayıp/ROI (ölçülen metriklerden) ---
    try:
        loss = _fl.estimate_loss(
            dom_ms=metrics_x["dom_ms"],
            slow_count=metrics_x["slow_count"],
            bad_count=metrics_x["bad_count"],
        )
        band = str(loss.get("loss_band_pct") or "").strip()
        assert band and "-" in band, f"gecersiz loss_band_pct: {loss}"
        lo_pct = float(band.split("-")[0]) / 100.0
        monthly_low = revenue_eur * lo_pct
        assert monthly_low > 0, f"aylik kayip hesaplanamadi: {monthly_low}"

        shock = _pc.build_vla_proof_card(domain, metrics_x, turkish=True)
        card_text = str(shock.get("card_text") or "").strip()
        assert len(card_text) >= 40, f"kanit karti yetersiz: {shock}"
        assert domain.lower() in card_text.lower(), "kanit kartinda hedef domain gecmiyor"
        bad_p = _has_bad_phrase(card_text)
        assert not bad_p, f"kanit kartinda yasakli/placeholder ifade: {bad_p}"

        has_metric_ref = any(
            tok in card_text.lower()
            for tok in (str(metrics_x["dom_ms"]), "ms", "yavaş", "yavas", "hata", "süre", "sure", "%")
        )
        _qcheck(
            "evidence_specificity",
            has_metric_ref,
            f"Kanıt kartı {domain} adını ve teknik metrik bağlamını içeriyor ({len(card_text)} krk)",
            weight=8,
        )
        _qcheck(
            "roi_exceeds_5000_eur",
            monthly_low > 5000.0,
            f"ciro_girdisi={revenue_eur:.0f} EUR, band={band}% -> aylık alt sınır={monthly_low:.0f} EUR",
            weight=8,
        )
        _ok(
            "2_evidence_roi",
            f"band={band}% (ciro_girdisi={revenue_eur:.0f} EUR -> aylik>={monthly_low:.0f} EUR); "
            f"kanit={len(card_text)} krk; 5000 EUR uzeri ROI={'EVET' if monthly_low > 5000 else 'DUSUK_CIRO'}",
            loss_band=band,
            revenue_input_eur=revenue_eur,
            monthly_low_eur=round(monthly_low, 2),
            proof_len=len(card_text),
        )
    except Exception as exc:
        _bad("2_evidence_roi", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 3) Diagnostic -> HMAC -> Webchat/Demo (Güven bloğu, sıfır risk, opt-in 7 gün, profesyonel link) ---
    try:
        r3 = orch.stage3_diagnostic(tid_x, domain, monthly_low, 12)
        assert r3.get("ok"), r3
        r4 = orch.stage4_webchat_handoff(tid_x, domain)
        assert r4.get("ok") and r4.get("webchat_token"), r4
        token_x = str(r4["webchat_token"])

        from nirvana.webchat_api import _validate_diagnostic_token
        valid_x = _validate_diagnostic_token(token_x)
        assert valid_x[0] is True and valid_x[1] == tid_x, valid_x

        r4y = orch.stage4_webchat_handoff(tid_y, domain_y)
        token_y = str(r4y.get("webchat_token") or "")
        cross = token_y and _validate_diagnostic_token(token_y)
        assert not (cross and cross[0] is True and cross[1] == tid_x), "Y tokeni X tenantinda gecerli!"

        base = f"http://127.0.0.1:{getattr(config, 'WEBCHAT_PORT', 8765)}"
        statuses: dict[str, int] = {}
        demo_html = ""
        with httpx.Client(timeout=90.0) as cli:
            for path in ("diagnostic", "demo", "webchat"):
                resp = cli.get(f"{base}/{path}", params={"t": token_x})
                statuses[path] = resp.status_code
                assert resp.status_code == 200, (path, resp.status_code, resp.text[:200])
                assert tid_x in resp.text, f"{path} sayfasinda tenant yok"
                bad_p = _has_bad_phrase(resp.text)
                assert not bad_p, f"{path} HTML icinde yasakli/placeholder: {bad_p}"
                if path == "demo":
                    demo_html = resp.text
                if path in ("demo", "webchat"):
                    low_html = resp.text.lower()
                    assert any(k in low_html for k in ("payoneer", "5.000", "5000", "odeme", "ödeme", "checkout")), (
                        f"{path} ekraninda odeme/Payoneer CTA gorunmuyor"
                    )

            low_demo = demo_html.lower()
            has_clickable_pay = bool(
                re.search(r'<a[^>]+href=["\'][^"\']*payoneer[^"\']*["\']', demo_html, flags=re.IGNORECASE)
            )
            trust_hits = [k for k in ("nda", "sla", "fatura", "sha") if k in low_demo]
            has_refund_sla = ("iade garantili" in low_demo or "i̇ade garantili" in low_demo) and "sla" in low_demo
            has_readonly_zero_risk = any(
                k in low_demo for k in ("salt okunur", "read-only", "şifre", "sifre", "admin erişim")
            )
            has_7day_preview = any(
                k in low_demo for k in ("7 gün", "7 gun", "7-day", "önizleme", "onizleme")
            )
            has_brand_sig = "devsolve" in low_demo

            _qcheck(
                "demo_clickable_payoneer_and_trust",
                has_clickable_pay and len(trust_hits) >= 4 and has_refund_sla,
                f"tıklanabilir_payoneer={has_clickable_pay}, güven_blokları={trust_hits}, iade_garantili_sla={has_refund_sla}",
                weight=12,
            )
            _qcheck(
                "demo_zero_risk_and_link_presentation",
                has_readonly_zero_risk and has_brand_sig,
                f"salt_okunur_guvence={has_readonly_zero_risk}, kurumsal_imza={has_brand_sig}, optin_7gun={has_7day_preview}",
                weight=8,
            )

            t_ask0 = time.monotonic()
            ask = cli.post(
                f"{base}/api/demo-ask",
                json={
                    "agency": "Live Test",
                    "profit": int(monthly_low),
                    "clients": 12,
                    "lang": "tr",
                    "question": "Güvenli mi, şifre gerekiyor mu? Kar marjı, SLA, fatura ve ödeme süreci nasıl çalışır?",
                },
            )
            ask_s = time.monotonic() - t_ask0
            assert ask.status_code == 200, (ask.status_code, ask.text[:200])
            j = ask.json()
            answer = str(j.get("reply") or j.get("answer") or "").strip()
            assert len(answer) >= 40, f"demo-ask yaniti cok kisa/bos: {j}"
            bad_p = _has_bad_phrase(answer)
            assert not bad_p, f"demo-ask yanitinda yasakli ifade: {bad_p}"
            low = answer.lower()
            assert any(k in low for k in ("5.000", "5000", "payoneer", "ödeme", "odeme")), answer[:200]
            assert any(k in low for k in ("sla", "nda", "fatura", "invoice", "kanit", "kanıt")), answer[:200]
            _qcheck(
                "demo_ask_speed_and_persuasion",
                ask_s <= 15.0 and len(answer) >= 80 and _has_calm_authority_tone(answer),
                f"süre={ask_s:.2f}s, uzunluk={len(answer)} krk, sakin_ton={_has_calm_authority_tone(answer)}",
                weight=8,
            )

        from webchat_core import ensure_session, get_session
        from webchat_server import _brain_reply

        sid = f"live-{ts_tag}"
        sess = ensure_session(sid, name="Live Test", lang="tr", source="webchat")
        sess = get_session(sid) or sess
        t_ws0 = time.monotonic()
        reply, _meta = asyncio.run(_brain_reply(sess, "Odeme linkini gonderir misiniz? 5000 EUR hazirim."))
        ws_s = time.monotonic() - t_ws0
        reply = str(reply or "").strip()
        assert len(reply) >= 30, f"webchat cevap cok kisa: {reply}"
        bad_p = _has_bad_phrase(reply)
        assert not bad_p, f"webchat yanitinda yasakli ifade: {bad_p}"
        assert any(k in reply.lower() for k in ("payoneer", "5.000", "5000", "link", "ödeme", "odeme")), reply[:200]
        _qcheck(
            "webchat_closing_speed_and_tone",
            ws_s <= 15.0 and _has_calm_authority_tone(reply),
            f"kapanış yanıt süresi={ws_s:.2f}s, uzunluk={len(reply)} krk, sakin_ton={_has_calm_authority_tone(reply)}",
            weight=7,
        )

        from nirvana import contract_pack as _cp
        pack = _cp.build_pack(company="Live Test A.S.", domain=domain)
        for key in ("nda", "sla", "proforma_invoice", "disclaimer"):
            val = str(pack.get(key) or "").strip()
            assert len(val) >= 40, f"pack eksik/kisa: {key}"
            assert not _has_bad_phrase(val), f"pack placeholder/yasakli iceriyor: {key}"
        assert "5.000 EUR" in pack["proforma_invoice"] and "SLA" in pack["sla"]

        r5 = orch.stage5_checkout(tid_x, link)
        assert r5.get("ok") and int(r5.get("amount") or 0) == 5000, r5

        from nirvana import anti_spam_cadence as _asc
        stages = [int(s.get("after_hours") or 0) for s in _asc.FOLLOWUP_STAGES]
        assert 24 in stages and 72 in stages, stages
        _ts.touch_start(TEST_CHAT_ID, company="Live Test A.S.", turkish=True)
        _ts.mark_payment(TEST_CHAT_ID)
        due = _ts.due_followups()
        assert isinstance(due, list)

        svc_health = _probe_optional_services()
        broken_opt = {k: v for k, v in svc_health.items() if v.get("configured") and not v.get("ok")}
        assert not broken_opt, f"tanimli servis erisilemiyor: {broken_opt}"

        _ok(
            "3_diagnostic_webchat_demo_trust_link",
            f"HTTP={statuses}; demo-ask={len(answer)}krk/{ask_s:.1f}s; WS={len(reply)}krk/{ws_s:.1f}s; "
            f"NDA/SLA/İadeSLA/Fatura/SHA; link=5000EUR; follow-up={stages}; opt_svc={svc_health}",
            http=statuses,
            handed_token_prefix=token_x[:24],
            demo_ask_len=len(answer),
            demo_ask_s=round(ask_s, 2),
            ws_reply_s=round(ws_s, 2),
            reply_preview=reply[:140],
            optional_services=svc_health,
        )
    except Exception as exc:
        _bad("3_diagnostic_webchat_demo_trust_link", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 4) İmzalı e-posta ONAYLA/İADE gönderimi + fulfillment_ready=False iken worker BAŞLAMAZ ---
    try:
        sm_link = orch._stage_machine
        sm_link.set_customer_link(tid_x, TEST_CHAT_ID, domain)
        r6 = orch.stage6_payment_verified(
            tid_x,
            payment_info={"amount": 5000, "currency": "EUR", "reference": f"LIVE-TEST-{ts_tag}"},
        )
        assert r6.get("ok"), r6
        assert r6.get("patron_approval_pending") is True and r6.get("delivery_started") is False

        notify_email = _oe.pending_for(tid_x)
        if not notify_email.get("approve_token"):
            _oe.notify_payment_approval_email(
                tid_x,
                domain=domain,
                chat_id=TEST_CHAT_ID,
                reference=f"LIVE-TEST-{ts_tag}",
            )
            notify_email = _oe.pending_for(tid_x)
        assert notify_email.get("approve_token") and notify_email.get("refund_token"), notify_email
        email_sent = bool(notify_email.get("sent"))
        email_transport = str(notify_email.get("transport") or "")
        email_detail = str(notify_email.get("detail") or "")
        assert email_sent is True, f"Onay e-postasi gercekten gonderilemedi: transport={email_transport} detail={email_detail}"
        assert _ts.fulfillment_ready(TEST_CHAT_ID) is False, "onaysiz fulfillment_ready True!"

        # SADECE test chat_id kayıtlarını temizle — gerçek müşteri kuyruğuna DOKUNMA
        existing_jobs = [j for j in _dw.load_jobs() if int(j.get("chat_id") or 0) != TEST_CHAT_ID]
        existing_reports = [r for r in _dw.load_reports() if int(r.get("chat_id") or 0) != TEST_CHAT_ID]
        _dw.save_jobs(existing_jobs)
        _dw.save_reports(existing_reports)

        job = _dw.start_job(TEST_CHAT_ID, domain, "infra-sweep")
        assert job.get("ok"), job
        assert job["job"]["status"] == "awaiting_payment", job["job"]

        out = _dw.run_batch(notify=False)
        test_reports = [r for r in _dw.load_reports() if int(r.get("chat_id") or 0) == TEST_CHAT_ID]
        assert len(test_reports) == 0, f"ONAYSIZ TEST TESLIMATI: {test_reports}"
        test_jobs = [j for j in _dw.load_jobs() if int(j.get("chat_id") or 0) == TEST_CHAT_ID]
        assert test_jobs and test_jobs[0].get("status") == "awaiting_payment", test_jobs

        _qcheck(
            "email_approval_gate_strict",
            True,
            f"İmzalı ONAYLA/İADE maili gönderildi ({email_transport}); onaysız teslimat=0",
            weight=12,
        )
        _ok(
            "4_email_approval_wait_and_gate_proof",
            f"imzalı ONAYLA/İADE e-postası sent={email_sent} "
            f"(transport={email_transport}, detail={email_detail}); "
            f"fulfillment_ready=False; test delivered=0 (batch={out}); job=awaiting_payment",
            tenant_x=tid_x,
            tenant_y=tid_y,
            chat_id=TEST_CHAT_ID,
            domain=domain,
            reference=f"live-{ts_tag}",
            link=link,
            email_sent=email_sent,
            email_transport=email_transport,
            email_detail=email_detail,
            approval_email_to=notify_email.get("to") or config.OWNER_EMAIL,
            job_id=job["job"]["job_id"],
        )
    except Exception as exc:
        _bad("4_email_approval_wait_and_gate_proof", f"{type(exc).__name__}: {exc}")
        return 1

    qsummary = _quality_score()
    ctx = {
        "tenant_x": tid_x,
        "tenant_y": tid_y,
        "chat_id": TEST_CHAT_ID,
        "domain": domain,
        "domain_y": domain_y,
        "revenue_eur": revenue_eur,
        "reference": f"live-{ts_tag}",
        "link": link,
        "ts": ts_tag,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _save_json(CTX_PATH, ctx)
    _save_json(
        REPORT_PATH,
        {
            "phase": "prepare_done_awaiting_email_approval",
            "ctx": ctx,
            "steps": STEPS,
            "quality": qsummary,
            "ok": all(s["ok"] for s in STEPS),
        },
    )
    print(f"\n=== NİTELİK & DÖNÜŞÜM SKORU: {qsummary['score']}/100 ({qsummary['passed']}/{qsummary['total']}) ===")
    print("=== DUR: PATRON E-POSTA ONAYI BEKLENIYOR ===")
    print(f"{config.OWNER_EMAIL} adresine gonderilen imzali ONAYLA baglantisini tiklayin: tenant={tid_x}")
    return 0


# --------------------------------------------------------------------------- #
# Onay sonrası: Adım 6-8
# --------------------------------------------------------------------------- #
def cmd_resume() -> int:
    import httpx
    from nirvana import b2b_orchestrator as _orch_mod
    from nirvana import delivery_worker as _dw
    from nirvana import error_classifier as _ec
    from nirvana import sentinel as _sn
    from nirvana import subscription_lifecycle as _sl
    import owner_email as _oe
    import telegram_sessions as _ts

    ctx = _load_ctx()
    if not ctx:
        print("HATA: ctx yok — önce prepare çalıştırın")
        return 1
    tid = ctx["tenant_x"]
    tid_y = ctx["tenant_y"]
    chat = int(ctx["chat_id"])
    dom = ctx["domain"]
    orch = _orch_mod.orchestrator()

    # --- 6a) İmzalı e-posta ONAYLA etkisi doğrulandı mı? ---
    try:
        rec = orch._stage_machine.get_state(tid)
        approved_at = rec.get("patron_approved_at")
        assert approved_at, f"patron_approved_at yok — imzalı e-posta ONAYLA tıklanmamış (stage={rec.get('current_stage')})"
        assert rec.get("current_stage") == "stage_7_vla_delivery", rec.get("current_stage")
        tstate = (orch._state.get("tenants") or {}).get(tid) or {}
        assert tstate.get("delivery_approved") is True, "approve_delivery calismamis"
        assert _ts.fulfillment_ready(chat) is True, "onay sonrasi fulfillment_ready True degil"
        existing_jobs = [j for j in _dw.load_jobs() if int(j.get("chat_id") or 0) == chat]
        assert existing_jobs, "onay ile kuyruk tetiklenmedi (is yok)"
        oe_st = _oe.status()
        assert oe_st.get("used_links", 0) >= 1, "imzali e-posta onay linki kullanilmamis"
        _ok(
            "6a_email_onayla_autonomous_trigger",
            f"imzali e-posta ONAYLA -> stage={rec.get('current_stage')} onay={approved_at}; "
            f"fulfillment_ready=True; kullanilan imzali link={oe_st.get('used_links')}; "
            f"otonom kuyruk isi={existing_jobs[0].get('job_id')} ({existing_jobs[0].get('service')})",
            approved_at=approved_at,
            first_job=existing_jobs[0].get("job_id"),
        )
    except Exception as exc:
        _bad("6a_email_onayla_autonomous_trigger", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 6b) 4 servis + P0/P1/P2 aksiyon odaklı nitelikli final rapor ---
    try:
        for svc in CORE_SERVICES:
            _dw.start_job(chat, dom, svc)  # idempotent
        for _round in range(6):
            _dw.run_batch(notify=False, limit=5)
            jobs = [j for j in _dw.load_jobs() if int(j.get("chat_id") or 0) == chat]
            pending = [j for j in jobs if j.get("status") in ("queued", "awaiting_payment", "running")]
            if not pending:
                break

        reports = [r for r in _dw.load_reports() if int(r.get("chat_id") or 0) == chat]
        services_done = {str(r.get("service")) for r in reports}
        missing = [s for s in CORE_SERVICES if s not in services_done]
        assert not missing, f"eksik servis raporu: {missing}; mevcut={sorted(services_done)}"

        all_report_text_parts: list[str] = []
        for r in reports:
            findings = [str(f).strip() for f in (r.get("findings") or []) if str(f).strip()]
            assert findings, f"bos bulgu listesi: {r.get('service')} ({r.get('report_id')})"
            joined = " ".join(findings)
            assert not _has_bad_phrase(joined), f"raporda placeholder/yasakli ifade: {r.get('service')}"
            if r.get("domain"):
                assert str(r.get("domain")).lower() == dom.lower(), f"tenant/domain karismis: {r}"
            all_report_text_parts.append(joined)
            all_report_text_parts.append(json.dumps(r, ensure_ascii=False, default=str))

        combined_reports = " ".join(all_report_text_parts).lower()
        has_priority = any(k in combined_reports for k in ("p0", "p1", "p2", "kritik", "yüksek öncelik", "priority"))
        has_actionable = any(k in combined_reports for k in ("aksiyon", "öneri", "oneri", "fix", "düzelt", "duzelt"))
        has_delta_or_ver = any(k in combined_reports for k in ("delta", "iyileşme", "rule_version", "sha256", "version"))
        has_cobrand = any(k in combined_reports for k in ("powered by devsolve", "tavsiye", "referans", "co_brand"))
        _qcheck(
            "motor_p0_p1_p2_and_actionability",
            has_priority and has_actionable,
            f"priority_marker={has_priority}, actionable={has_actionable}, delta_or_version={has_delta_or_ver}, cobrand_ref={has_cobrand}",
            weight=15,
        )

        final_lines = [
            "FINAL RAPOR — CANLI TEST",
            f"Tenant: {tid} | Domain: {dom} | Chat: {chat}",
            f"Raporlar: {[r.get('report_id') for r in reports]}",
        ]
        for r in reports:
            final_lines.append(
                f"- {r.get('report_id')} | {r.get('service')} | {r.get('status')} | "
                f"{(r.get('findings') or [''])[0]}"
            )
        _tg_backup("\n".join(final_lines))
        _ok(
            "6b_four_services_final_report",
            f"4 servis nitelikli tamam: {sorted(services_done)}; raporlar={[r.get('report_id') for r in reports]}",
            reports=[r.get("report_id") for r in reports],
            services=sorted(services_done),
            priority_marker=has_priority,
            actionable=has_actionable,
            delta_or_version=has_delta_or_ver,
            cobrand_ref=has_cobrand,
        )
    except Exception as exc:
        _bad("6b_four_services_final_report", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 6c) Opt-in 7 günlük kilidi (varsa) + 30 günlük yaşam döngüsü ---
    try:
        sub = _sl.get_subscription(tid)
        assert sub and sub.get("mode") == "active", sub
        sub_state = _read_state("subscriptions.json", {}) or {}
        subs = sub_state.get("subscriptions") or {}

        # Opsiyonel: yeni PR ile eklenen opt-in 7 günlük önizleme kilidi doğrulaması
        preview_check = "not_implemented_yet"
        for fn_name in ("is_preview_expired", "check_preview_expiry", "preview_status"):
            fn = getattr(_sl, fn_name, None)
            if callable(fn):
                preview_check = f"found:{fn_name}"
                break
        _qcheck(
            "preview_7day_lock_hook",
            preview_check != "not_implemented_yet",
            f"durum={preview_check} (PR merge sonrası zorunlu)",
            weight=5,
        )

        # Gün 26: yenileme uyarısı
        srow = dict(subs[tid])
        srow["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 4 * 86400))
        srow["warning_sent"] = {}
        subs[tid] = srow
        sub_state["subscriptions"] = subs
        _write_state("subscriptions.json", sub_state)
        warns = _sl.check_expiry_warnings(tid)
        assert warns.get("ok") and any(w.get("send") for w in (warns.get("warnings") or [])), warns
        _tg_backup(
            f"⏳ YENİLEME UYARISI (canlı test {tid}): aboneliğin bitmesine {warns.get('days_left')} gün kaldı — "
            "30 günlük motor 5.000 EUR sabit Payoneer + imzalı e-posta onayı ile yenilenir."
        )
        _ok("6c_day25_27_renewal_warning", f"kalan={warns.get('days_left')} gun; uyarilar={warns.get('warnings')}")

        # Gün 31: pasif mod
        srow = dict(subs[tid])
        srow["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400))
        subs[tid] = srow
        sub_state["subscriptions"] = subs
        _write_state("subscriptions.json", sub_state)
        exp = _sl.check_expiry(tid)
        assert exp.get("expired") is True and exp.get("mode") == "passive", exp
        _ok("6c_day30_passive_mode", f"mode={exp.get('mode')} expired={exp.get('expired')}")

        # Reaktivasyon
        renewal = _sl.renew_subscription(tid, payment_confirmed=True)
        assert renewal.get("ok") and renewal.get("mode") == "active", renewal
        _ok(
            "6c_renewal_reactivation",
            f"yenilendi: mode={renewal.get('mode')} count={renewal.get('renewal_count')} "
            f"expires={renewal.get('expires_at')}",
        )

        # Geri dönen müşteri tanıma
        mem_tenant = _sl.customer_memory_summary(tid)
        mem_chat = _dw.customer_memory(chat)
        assert mem_tenant and mem_chat.get("returning") is True, (mem_tenant, mem_chat)
        assert mem_chat.get("last_report"), mem_chat
        _ok(
            "6c_returning_customer_recognition",
            f"musteri hatirlandi: last_report={mem_chat.get('last_report')} "
            f"rapor_sayisi={len(mem_chat.get('reports') or [])}",
            memory=mem_chat,
        )
    except Exception as exc:
        _bad("6c_lifecycle", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 6d) İADE: patrona imzalı İADE e-postası + imzalı POST ile durdurma ---
    try:
        req_iade = _oe.request_refund_email(int(chat), tenant_hint=tid, requested_by="live_test")
        refund_token = str((req_iade.get("links") or {}).get("refund_token") or "")
        assert refund_token, req_iade
        port_w = int(getattr(config, "WEBCHAT_PORT", 8765) or 8765)
        with httpx.Client(timeout=12.0) as cli:
            resp_iade = cli.post(f"http://127.0.0.1:{port_w}/owner/refund", data={"token": refund_token})
        assert resp_iade.status_code == 200, f"iade link POST {resp_iade.status_code}: {resp_iade.text[:180]}"
        assert _ts.fulfillment_ready(chat) is False, "iade sonrasi fulfillment_ready True kaldi"
        assert _ts.is_refunded(chat) is True, "is_refunded False"
        _dw.start_job(chat, dom, "vla-demo")
        _dw.run_batch(notify=False, limit=5)
        jobs = [j for j in _dw.load_jobs() if int(j.get("chat_id") or 0) == chat]
        assert all(j.get("status") != "delivered" for j in jobs if j.get("service") == "vla-demo"), (
            f"iade sonrasi teslimat surdu: {jobs}"
        )
        _ok(
            "6d_email_iade_stops_delivery",
            f"imzali IADE e-postasi ({req_iade.get('sent')}, {req_iade.get('transport')}) + POST "
            f"/owner/refund -> fulfillment_ready=False; teslimat durdu",
            email_sent=bool(req_iade.get("sent")),
            email_transport=req_iade.get("transport"),
            refund_http=int(resp_iade.status_code),
        )
    except Exception as exc:
        _bad("6d_email_iade_stops_delivery", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 7) İzole self-healing canlı kurtarma (webchat SIGKILL -> systemd kurtarır) ---
    try:
        port = int(getattr(config, "WEBCHAT_PORT", 8765) or 8765)
        url = f"http://127.0.0.1:{port}/health"
        with httpx.Client(timeout=3.0) as cli:
            assert cli.get(url).status_code == 200, "webchat onceden saglikli degil"
        t0 = time.monotonic()
        subprocess.run(
            ["systemctl", "kill", "-s", "SIGKILL", "nirvana-webchat.service"],
            check=False,
            capture_output=True,
            timeout=15,
        )
        recovered = None
        with httpx.Client(timeout=2.0) as cli:
            for _ in range(100):
                try:
                    if cli.get(url).status_code == 200:
                        recovered = time.monotonic() - t0
                        break
                except Exception:
                    pass
                time.sleep(0.25)
        assert recovered is not None, "webchat 25sn icinde kurtarilmadi"
        assert recovered < 15.0, f"kurtarma cok yavas: {recovered:.1f}s"
        cls = _ec.classify("process SIGKILL exit_code=-9", exit_code=-9)
        snap = _sn.run_batch(dry_run=True)
        _ok(
            "7_self_healing_live_recovery",
            f"webchat SIGKILL -> /health 200 tekrar {recovered:.2f} sn (systemd Restart/Watchdog); "
            f"error_classifier={cls.get('kind')} sentinel_skor={snap.get('score')}",
            mttr_s=round(recovered, 2),
            classifier=cls.get("kind"),
            sentinel_score=snap.get("score"),
        )
    except Exception as exc:
        _bad("7_self_healing_live_recovery", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 8) TEMİZLİK ---
    try:
        cleanup_report = _cleanup_test_artifacts(tid, tid_y, chat)
        _ok("8_cleanup", f"test verileri temizlendi: {cleanup_report}")
    except Exception as exc:
        _bad("8_cleanup", f"{type(exc).__name__}: {exc}")
        return 1

    qsummary = _quality_score()
    all_ok = all(s["ok"] for s in STEPS)
    _save_json(
        REPORT_PATH,
        {
            "phase": "resume_done",
            "ctx": ctx,
            "steps": STEPS,
            "quality": qsummary,
            "ok": all_ok,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )
    print(f"\n=== RESUME NİTELİK SKORU: {qsummary['score']}/100 ({qsummary['passed']}/{qsummary['total']}) ===")
    print("=== CANLI SENARYO SONUC: " + ("GECTI" if all_ok else "KALDI") + " ===")
    return 0 if all_ok else 1


def _cleanup_test_artifacts(tid: str, tid_y: str, chat: int) -> dict[str, Any]:
    from nirvana import delivery_worker as _dw
    import telegram_sessions as _ts

    tids = {tid, tid_y}
    removed: dict[str, Any] = {}

    stages = _read_state("tenant_stages.json", {}) or {}
    recs = stages.get("tenants") if isinstance(stages.get("tenants"), dict) else stages
    if isinstance(recs, dict):
        for t in tids:
            recs.pop(t, None)
        _write_state("tenant_stages.json", stages)
        removed["tenant_stages"] = sorted(tids)

    pipe = _read_state("b2b_pipeline_state.json", {}) or {}
    if isinstance(pipe.get("tenants"), dict):
        for t in tids:
            pipe["tenants"].pop(t, None)
        _write_state("b2b_pipeline_state.json", pipe)
        removed["pipeline_state"] = sorted(tids)

    q = _read_state("daily_quota.json", {}) or {}
    quotas = q.get("quotas") or {}
    for key in list(quotas.keys()):
        if str(key).startswith(tuple(tids)):
            quotas.pop(key, None)
    _write_state("daily_quota.json", q)

    ev = _read_state("evidence_snapshots.json", {}) or {}
    snaps = ev.get("snapshots") if isinstance(ev.get("snapshots"), list) else []
    kept = [s for s in snaps if s.get("tenant_id") not in tids]
    ev["snapshots"] = kept
    _write_state("evidence_snapshots.json", ev)
    removed["evidence_removed"] = len(snaps) - len(kept)

    sub = _read_state("subscriptions.json", {}) or {}
    subs = sub.get("subscriptions") if isinstance(sub.get("subscriptions"), dict) else {}
    for t in tids:
        subs.pop(t, None)
    sub["subscriptions"] = subs
    _write_state("subscriptions.json", sub)

    for mem_name in ("customer_memory.json", "tenant_customer_memory.json"):
        mem = _read_state(mem_name, None)
        if isinstance(mem, dict):
            changed = False
            for t in tids:
                if t in mem:
                    mem.pop(t, None)
                    changed = True
            if changed:
                _write_state(mem_name, mem)

    jobs = _dw.load_jobs()
    jobs_kept = [j for j in jobs if int(j.get("chat_id") or 0) != chat]
    reports = _dw.load_reports()
    reports_kept = [r for r in reports if int(r.get("chat_id") or 0) != chat]
    _dw.save_jobs(jobs_kept)
    _dw.save_reports(reports_kept)
    removed["delivery_jobs_removed"] = len(jobs) - len(jobs_kept)
    removed["delivery_reports_removed"] = len(reports) - len(reports_kept)

    try:
        path = Path(_ts.PATH)
        data = _load_json(path, {}) or {}
        if str(chat) in data:
            data.pop(str(chat), None)
            _save_json(path, data)
            removed["telegram_session"] = chat
    except Exception:
        pass

    try:
        p = config.ROOT / "nirvana" / "state" / "agency_partners.json"
        rows = _load_json(p, []) or []
        kept_rows = [r for r in rows if int(r.get("chat_id") or 0) != chat]
        if len(kept_rows) != len(rows):
            _save_json(p, kept_rows)
            removed["partners_removed"] = len(rows) - len(kept_rows)
    except Exception:
        pass

    removed["ctx_removed"] = bool(CTX_PATH.exists())
    try:
        if CTX_PATH.exists():
            CTX_PATH.unlink()
    except Exception:
        pass

    stages2 = _read_state("tenant_stages.json", {}) or {}
    recs2 = stages2.get("tenants") if isinstance(stages2.get("tenants"), dict) else stages2
    assert not any(t in (recs2 or {}) for t in tids), "test tenant hala state'te"
    return removed


def cmd_cleanup() -> int:
    ctx = _load_ctx()
    if not ctx:
        report = _load_json(REPORT_PATH, {}) or {}
        ctx = report.get("ctx") or {}
    if not ctx:
        print("Temizlenecek test ctx yok.")
        return 0
    res = _cleanup_test_artifacts(ctx["tenant_x"], ctx["tenant_y"], int(ctx["chat_id"]))
    print(json.dumps({"cleanup": res}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="live_scenario_test")
    ap.add_argument("phase", choices=["prepare", "resume", "cleanup"])
    ap.add_argument("--domain", default=DEFAULT_TEST_DOMAIN, help="Gerçek test hedef domain (X)")
    ap.add_argument("--domain-y", default="iana.org", help="İzolasyon testi için ikinci gerçek domain (Y)")
    ap.add_argument("--revenue-eur", type=float, default=DEFAULT_REVENUE_EUR, help="Senaryo aylık ciro girdisi (EUR)")
    a = ap.parse_args(argv)
    if a.phase == "prepare":
        return cmd_prepare(a.domain.strip(), a.domain_y.strip(), float(a.revenue_eur))
    if a.phase == "resume":
        return cmd_resume()
    return cmd_cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
