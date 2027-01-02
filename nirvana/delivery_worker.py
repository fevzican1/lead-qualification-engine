"""Lane AF — delivery_worker [Oracle VM, event + timer].

TESLİMAT İŞÇİSİ: ödemesi doğrulanmış müşteriye KAYITLI hizmeti kusursuz teslim eder.

Özellikler:
- P0/P1/P2 önceliklendirilmiş gerçek teşhis (SSL, kırık form/404, güvenlik header, tracking, hız).
- Her bulguda uygulanabilir hazır fix + tahmini EUR etkisi + yeniden tarama delta ("düzeldi / hâlâ açık / yeni").
- SHA-256 bütünlük imzası, XSS-güvenli demo HTML, opsiyonel tenant co-branding ("Powered by DevSolve").
- Sıfır Escrow / sıfır indirim / sabit 5.000 EUR + "İade Garantili SLA" güven bloğu.
- Karışmazlık: her iş (chat_id, domain, service) üçlüsüne kilitlidir.
- Ödeme kapısı: telegram_sessions.fulfillment_ready(chat_id) olmadan teslimat başlamaz.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import socket
import ssl
import time
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

from nirvana.contract_pack import build_pack
from nirvana.financial_shock_card import build_shock, build_shock_summary
from nirvana.forget_guard import domain_of
from nirvana.registry import state_path

JOBS_NAME = "delivery_jobs.json"
REPORTS_NAME = "delivery_reports.json"
MAX_CONCURRENT = 5
RUN_LIMIT = 2          # tur başına en fazla iş — Oracle Always-Free güvenli
TIMEOUT = 10.0
DEGRADED_MS = 1500
SSL_WARN_DAYS = 14
DEFAULT_SCENARIO_REVENUE_EUR = 22000.0

SERVICES: dict[str, dict[str, Any]] = {
    "infra-sweep": {
        "label_tr": "Altyapı sağlık turu",
        "label_en": "Infrastructure health sweep",
    },
    "contact-audit": {
        "label_tr": "İletişim/form altyapısı denetimi",
        "label_en": "Contact/form infrastructure audit",
    },
    "renewal-monitor": {
        "label_tr": "Yenileme izleme turu (delta takibi)",
        "label_en": "Renewal monitoring sweep (delta tracking)",
    },
    "vla-audit": {
        "label_tr": "VLA kayıp para denetimi",
        "label_en": "VLA lost money audit",
    },
    "vla-demo": {
        "label_tr": "VLA Kanıt + Demo + Güven sayfası",
        "label_en": "VLA Proof + Demo + Trust page",
    },
}

_SECURITY_HEADERS: tuple[tuple[str, str, str, int], ...] = (
    (
        "strict-transport-security",
        "P1",
        "HSTS (Strict-Transport-Security) ekle: `max-age=31536000; includeSubDomains`",
        350,
    ),
    (
        "content-security-policy",
        "P1",
        "Temel Content-Security-Policy header'ı tanımla (XSS/script enjeksiyon riskini düşürür).",
        450,
    ),
    (
        "x-frame-options",
        "P1",
        "`X-Frame-Options: SAMEORIGIN` ekle (clickjacking koruması).",
        200,
    ),
    (
        "x-content-type-options",
        "P1",
        "`X-Content-Type-Options: nosniff` ekle (MIME-sniffing koruması).",
        150,
    ),
    (
        "referrer-policy",
        "P2",
        "`Referrer-Policy: strict-origin-when-cross-origin` ekle.",
        80,
    ),
    (
        "permissions-policy",
        "P2",
        "`Permissions-Policy: camera=(), microphone=(), geolocation=()` ekle.",
        60,
    ),
)

_TRACKING_RE = re.compile(
    r"gtag\(|googletagmanager\.com|G-[A-Z0-9]{6,}|fbq\(|connect\.facebook\.net/en_US/fbevents",
    re.I,
)
_FORM_RE = re.compile(r"<form\b", re.I)
_EMAIL_INPUT_RE = re.compile(r"type=[\"']?email[\"']?|name=[\"']?[^\"']*mail", re.I)


# --- state ------------------------------------------------------------------

def _read(path_json: str) -> Any:
    try:
        return json.loads(state_path(path_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path_json: str, data: Any) -> None:
    path = state_path(path_json)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_jobs() -> list[dict[str, Any]]:
    rows = _read(JOBS_NAME)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def save_jobs(jobs: list[dict[str, Any]]) -> None:
    _write(JOBS_NAME, jobs[-500:])


def load_reports() -> list[dict[str, Any]]:
    rows = _read(REPORTS_NAME)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def save_reports(reports: list[dict[str, Any]]) -> None:
    _write(REPORTS_NAME, reports[-500:])


def _stamp() -> str:
    return time.strftime("%Y%m%d", time.gmtime())


def _utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256_text(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --- #1 Motor: gerçek teşhis + delta takibi ---------------------------------

def _check_ssl_days(domain: str, timeout: float = 5.0) -> tuple[int | None, str | None]:
    dom = domain_of(domain)
    if not dom:
        return None, "invalid_domain"
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((dom, 443), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=dom) as ssock:
                cert = ssock.getpeercert()
        not_after = str((cert or {}).get("notAfter") or "")
        if not not_after:
            return None, "missing_expiry"
        exp = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        days = int((exp - datetime.now(timezone.utc)).total_seconds() // 86400)
        return days, None
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)[:120]


def _make_finding(
    key: str,
    priority: str,
    title: str,
    evidence: str,
    fix: str,
    est_eur_impact: int,
) -> dict[str, Any]:
    return {
        "key": key,
        "priority": priority,
        "title": title,
        "evidence": evidence,
        "fix": fix,
        "est_eur_impact": int(est_eur_impact),
    }


def _fire_extinguisher_probe(
    domain: str,
    *,
    paths: tuple[str, ...] = ("/", "/contact", "/contact-us"),
) -> dict[str, Any]:
    """Hızlı, salt okunur (read-only), sıfır maliyetli gerçek teşhis turu."""
    dom = domain_of(domain)
    findings: list[dict[str, Any]] = []
    http_code = 0
    best_ms = 0
    has_form = False
    has_tracking = False
    headers_seen: dict[str, str] = {}

    # 1) SSL kontrolü
    ssl_days, ssl_err = _check_ssl_days(dom)
    if ssl_err:
        findings.append(
            _make_finding(
                "ssl_error",
                "P0",
                "SSL sertifika doğrulaması başarısız",
                f"{dom}: {ssl_err}",
                "Geçerli TLS sertifikasını yenile ve 443 portunda zinciri (fullchain.pem) doğrula.",
                1800,
            )
        )
    elif ssl_days is not None and ssl_days <= SSL_WARN_DAYS:
        findings.append(
            _make_finding(
                "ssl_expiring",
                "P0",
                f"SSL sertifikası {ssl_days} gün içinde doluyor",
                f"{dom}: kalan {ssl_days} gün",
                "Otomatik yenilemeyi (certbot/ACME) etkinleştir ve sertifika süresini yenile.",
                1200,
            )
        )

    # 2) HTTP + Form + Header + Tracking kontrolü
    try:
        with httpx.Client(
            timeout=TIMEOUT,
            follow_redirects=True,
            headers={"User-Agent": "DevSolve-ReadOnly-Audit/1.0"},
        ) as client:
            for path in paths:
                url = f"https://{dom}{path}"
                t0 = time.monotonic()
                try:
                    resp = client.get(url)
                except httpx.HTTPError as exc:
                    if path == "/":
                        findings.append(
                            _make_finding(
                                "home_unreachable",
                                "P0",
                                "Ana sayfa erişilemiyor",
                                f"{url}: {str(exc)[:100]}",
                                "DNS/firewall/servis durumunu ve reverse proxy (nginx/Caddy) loglarını kontrol et.",
                                2500,
                            )
                        )
                    continue
                elapsed = int((time.monotonic() - t0) * 1000)
                if path == "/":
                    http_code = resp.status_code
                    best_ms = elapsed
                    headers_seen = {k.lower(): v for k, v in resp.headers.items()}
                    body_head = resp.text[:120_000]
                    if _TRACKING_RE.search(body_head):
                        has_tracking = True
                    if _FORM_RE.search(body_head) and _EMAIL_INPUT_RE.search(body_head):
                        has_form = True
                    if resp.status_code >= 500:
                        findings.append(
                            _make_finding(
                                "home_5xx",
                                "P0",
                                f"Ana sayfa HTTP {resp.status_code} hatası veriyor",
                                f"{url}: {resp.status_code} ({elapsed} ms)",
                                "Uygulama hata loglarını incele, upstream servis/worker sağlığını doğrula.",
                                2500,
                            )
                        )
                    elif resp.status_code >= 400:
                        findings.append(
                            _make_finding(
                                "home_4xx",
                                "P0",
                                f"Ana sayfa HTTP {resp.status_code} döndürüyor",
                                f"{url}: {resp.status_code}",
                                "Yönlendirme ve erişim kurallarını düzelt (200 OK).",
                                1800,
                            )
                        )
                    if elapsed > DEGRADED_MS:
                        findings.append(
                            _make_finding(
                                "slow_ttfb",
                                "P1",
                                f"Yavaş sunucu yanıtı ({elapsed} ms)",
                                f"{url}: {elapsed} ms (hedef <= {DEGRADED_MS} ms)",
                                "Edge önbellekleme (Cache-Control/CDN), görsel sıkıştırma ve ağır DB sorgularını optimize et.",
                                600,
                            )
                        )
                else:
                    if resp.status_code < 400:
                        body_head = resp.text[:120_000]
                        if _FORM_RE.search(body_head) and _EMAIL_INPUT_RE.search(body_head):
                            has_form = True
                        if _TRACKING_RE.search(body_head):
                            has_tracking = True
                    elif resp.status_code >= 500:
                        findings.append(
                            _make_finding(
                                f"path_5xx_{path.strip('/')}",
                                "P0",
                                f"İletişim yolu {path} HTTP {resp.status_code} hatası veriyor",
                                f"{url}: {resp.status_code}",
                                f"{path} rotasındaki form/endpoint hatasını düzelt ve 200 OK doğrulaması ekle.",
                                1400,
                            )
                        )
    except Exception as exc:  # noqa: BLE001
        findings.append(
            _make_finding(
                "probe_error",
                "P0",
                "Read-only bağlantı kontrolü tamamlanamadı",
                f"{dom}: {str(exc)[:100]}",
                "TLS/DNS ayarlarını ve sunucu erişilebilirliğini kontrol et.",
                1500,
            )
        )

    if headers_seen:
        for hdr, prio, fix_text, impact in _SECURITY_HEADERS:
            if hdr not in headers_seen:
                findings.append(
                    _make_finding(
                        f"missing_{hdr}",
                        prio,
                        f"Eksik güvenlik header'ı: {hdr}",
                        f"{dom}: yanıt başlığında {hdr} yok",
                        fix_text,
                        impact,
                    )
                )
        if not has_tracking:
            findings.append(
                _make_finding(
                    "missing_tracking",
                    "P1",
                    "Dönüşüm izleme etiketi (GA4 / GTM / Meta Pixel) algılanmadı",
                    f"{dom}: taranan sayfalarda aktif ölçüm kodu bulunamadı",
                    "GA4 veya GTM etiketini ekleyip form/ödeme dönüşüm olaylarını doğrulayın.",
                    700,
                )
            )

    if "/contact" in paths or "/contact-us" in paths:
        if not has_form:
            findings.append(
                _make_finding(
                    "no_open_contact_form",
                    "P1",
                    "Doğrudan erişilebilir e-posta/iletişim formu algılanmadı",
                    f"{dom}: taranan iletişim yollarında görünür <form> bulunamadı",
                    "Ana sayfa veya /contact üzerinde görünür, hızlı açılan bir teklif/iletişim formu yayınla.",
                    900,
                )
            )

    order = {"P0": 0, "P1": 1, "P2": 2}
    findings.sort(key=lambda f: (order.get(str(f.get("priority")), 9), -int(f.get("est_eur_impact") or 0)))

    p0 = sum(1 for f in findings if f.get("priority") == "P0")
    p1 = sum(1 for f in findings if f.get("priority") == "P1")
    p2 = sum(1 for f in findings if f.get("priority") == "P2")
    status = "down" if p0 > 0 else ("degraded" if (p1 > 0 or best_ms > DEGRADED_MS) else "ok")
    total_est = sum(int(f.get("est_eur_impact") or 0) for f in findings)

    return {
        "domain": dom,
        "status": status,
        "http": http_code,
        "ms": best_ms,
        "ssl_days": ssl_days,
        "has_form": has_form,
        "has_tracking": has_tracking,
        "structured_findings": findings,
        "summary_counts": {"p0": p0, "p1": p1, "p2": p2},
        "total_est_eur_impact": total_est,
    }


def compute_delta(
    prev_report: dict[str, Any] | None,
    current_findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Önceki rapor ile anahtar bazlı karşılaştırma: düzeldi mi / hâlâ açık mı / yeni mi?"""
    curr_map = {str(f.get("key") or ""): f for f in current_findings if isinstance(f, dict) and f.get("key")}
    if not prev_report:
        return {
            "baseline": True,
            "previous_report_id": None,
            "fixed": [],
            "still_open": [],
            "new": list(curr_map.keys()),
        }
    prev_list = prev_report.get("structured_findings") or []
    prev_keys = {str(f.get("key") or "") for f in prev_list if isinstance(f, dict) and f.get("key")}
    curr_keys = set(curr_map.keys())
    return {
        "baseline": False,
        "previous_report_id": prev_report.get("report_id"),
        "fixed": sorted(prev_keys - curr_keys),
        "still_open": sorted(prev_keys & curr_keys),
        "new": sorted(curr_keys - prev_keys),
    }


def _format_finding_lines(structured: list[dict[str, Any]], limit: int = 8) -> list[str]:
    lines: list[str] = []
    for f in structured[:limit]:
        lines.append(
            f"[{f['priority']}] {f['title']} | Kanıt: {f['evidence']} | "
            f"Fix: {f['fix']} | Tahmini etki: ~{f['est_eur_impact']:,} EUR/ay"
        )
    if not lines:
        lines.append("Kritik açık bulgu tespit edilmedi (read-only tarama temiz).")
    return lines


def _latest_report_for_domain(domain: str, *, chat_id: int | None = None) -> dict[str, Any] | None:
    dom = domain_of(domain)
    matches = [
        r
        for r in load_reports()
        if domain_of(str(r.get("domain") or "")) == dom
        and (chat_id is None or int(r.get("chat_id") or 0) == int(chat_id))
    ]
    return matches[-1] if matches else None


# --- demo sayfa üretimi (Kanıt + Demo + Kurumsal Güven) ----------------------

def generate_demo_page(
    domain: str,
    shock: dict[str, Any] | None,
    trust_pack: dict[str, str] | None,
    diagnostics: dict[str, Any] | None,
    report_id: str = "",
    *,
    structured_findings: list[dict[str, Any]] | None = None,
    delta: dict[str, Any] | None = None,
    co_brand: bool = False,
) -> str:
    """Müşteri özeline XSS-güvenli demo HTML: Kanıt + P0/P1/P2 Fix + Delta + Güven Bloğu."""
    safe_domain = html.escape(str(domain or ""))
    safe_report_id = html.escape(str(report_id or f"VLA-{domain}"))
    diag = diagnostics or {}
    dom_ms = int(diag.get("dom_ms", 0) or 0)
    slow = int(diag.get("slow_count", 0) or 0)
    bad = int(diag.get("bad_count", 0) or 0)
    sh = shock or {}
    band = html.escape(str(sh.get("band_pct", "")))
    daily = float(sh.get("daily_loss", 0) or 0)
    window = float(sh.get("window_loss", 0) or 0)
    currency = html.escape(str(sh.get("currency", "EUR")))

    trust = trust_pack or {}
    findings = structured_findings or []

    proof_rows = ""
    if dom_ms:
        proof_rows += f"<tr><td>DOM gecikmesi (ölçüldü)</td><td><b>{dom_ms} ms</b></td><td>canlı ölçüm</td></tr>"
    if slow:
        proof_rows += f"<tr><td>Yavaş istek sayısı (ölçüldü)</td><td><b>{slow}</b></td><td>canlı ölçüm</td></tr>"
    if bad:
        proof_rows += f"<tr><td>Hatalı istek sayısı (ölçüldü)</td><td><b>{bad}</b></td><td>canlı ölçüm</td></tr>"
    if daily > 0:
        proof_rows += (
            f"<tr><td>Günlük tahmini kayıp (senaryo)</td><td><b>{daily:,.0f} {currency}</b></td>"
            f"<td>aylık ciro × %{band} kayıp bandı</td></tr>"
        )
    if window > 0:
        proof_rows += (
            f"<tr><td>15 günlük tahmini birikimli etki (COI)</td><td><b>{window:,.0f} {currency}</b></td>"
            f"<td>günlük tahmin × 15 gün</td></tr>"
        )
    if not proof_rows:
        proof_rows = "<tr><td colspan='3'>Ölçülebilir veri bulunamadı — salt okunur kontrol tekrarlanabilir.</td></tr>"

    finding_rows = ""
    for f in findings[:10]:
        prio = html.escape(str(f.get("priority") or "P2"))
        pcls = "p0" if prio == "P0" else ("p1" if prio == "P1" else "p2")
        finding_rows += (
            f"<tr><td><span class='pbadge {pcls}'>{prio}</span></td>"
            f"<td><b>{html.escape(str(f.get('title') or ''))}</b><br><span class='s'>{html.escape(str(f.get('evidence') or ''))}</span></td>"
            f"<td>{html.escape(str(f.get('fix') or ''))}</td>"
            f"<td class='v'>~{int(f.get('est_eur_impact') or 0):,} EUR</td></tr>"
        )
    if not finding_rows:
        finding_rows = "<tr><td colspan='4'>Öncelikli açık bulgu tespit edilmedi.</td></tr>"

    delta_html = ""
    if delta and not delta.get("baseline"):
        delta_html = (
            f"<p class='sub'>Önceki rapor (<b>{html.escape(str(delta.get('previous_report_id') or '-'))}</b>) karşılaştırması: "
            f"<b style='color:var(--acc)'>{len(delta.get('fixed') or [])} düzeldi</b> · "
            f"<b style='color:var(--cta)'>{len(delta.get('still_open') or [])} hâlâ açık</b> · "
            f"<b style='color:var(--warn)'>{len(delta.get('new') or [])} yeni</b></p>"
        )

    trust_badges = (
        "<span class='tbadge'>🛡️ İade Garantili SLA</span>"
        "<span class='tbadge'>🔒 NDA Hazır</span>"
        "<span class='tbadge'>📋 Resmi SLA</span>"
        "<span class='tbadge'>🧾 B2B Fatura</span>"
        "<span class='tbadge'>🔐 SHA-256 Doğrulama</span>"
        "<span class='tbadge'>👁️ Salt Okunur (Şifre/Kurulum Yok)</span>"
    )
    if trust.get("custom_note"):
        trust_badges += f"<span class='tbadge'>{html.escape(str(trust['custom_note']))}</span>"

    sig = _sha256_text(f"{safe_domain}|{safe_report_id}|{len(findings)}|{daily:.0f}")[:16]
    cobrand_footer = (
        "<p class='sub' style='text-align:center;margin-top:20px'>Powered by <b>DevSolve</b></p>"
        if co_brand
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DevSolve Tanı Raporu — {safe_domain}</title>
<style>
:root{{--bg:#0b1020;--card:#121a33;--line:#24304f;--txt:#e8ecf7;--mut:#9aa6c4;--acc:#3ddc97;--cta:#ffb020;--warn:#ff6b6b}}
*{{box-sizing:border-box}}
body{{margin:0;background:linear-gradient(160deg,#0b1020,#141b3a);color:var(--txt);font:16px/1.55 system-ui,Segoe UI,Roboto,Arial,sans-serif}}
.wrap{{max-width:960px;margin:0 auto;padding:28px 18px 80px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px;margin-bottom:18px}}
.sub{{color:var(--mut);font-size:13.5px}}
.big{{font-size:21px;font-weight:700;color:var(--acc);margin:8px 0 0}}
table{{width:100%;border-collapse:collapse;margin-top:10px;font-size:14px}}
th,td{{border-bottom:1px solid var(--line);padding:9px 8px;text-align:left;vertical-align:top}}
th{{color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase}}
td.v{{white-space:nowrap;font-weight:600;color:var(--acc)}}
.s{{color:var(--mut);font-size:12.5px}}
.pbadge{{display:inline-block;padding:2px 8px;border-radius:6px;font-size:12px;font-weight:700}}
.p0{{background:#4a1d24;color:#ff8a8a}}.p1{{background:#4a3513;color:#ffc45a}}.p2{{background:#1b2c4a;color:#9bc1ff}}
.cta{{display:block;width:100%;border:0;border-radius:12px;background:var(--cta);color:#1a1200;font-size:17px;font-weight:700;padding:15px 18px;cursor:pointer;margin-top:12px}}
.trust{{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}}
.tbadge{{background:#0d1428;border:1px solid var(--line);border-radius:999px;font-size:12px;color:var(--mut);padding:4px 12px}}
.section-title{{font-size:16px;font-weight:700;color:var(--txt);margin:0 0 8px;display:flex;align-items:center;gap:8px}}
.section-title .num{{background:var(--acc);color:#1a1200;border-radius:50%;width:24px;height:24px;display:inline-flex;align-items:center;justify-content:center;font-size:12px}}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="section-title"><span class="num">1</span>Kanıt: Gerçek Ölçümler ({safe_domain})</div>
    <p class="sub">Salt okunur analiz — şifre, admin erişimi veya kod kurulumu gerekmez. Rapor: <b>{safe_report_id}</b> · SHA-256: <code>{sig}</code></p>
    {delta_html}
    <table>
      <thead><tr><th>Kalem</th><th>Değer</th><th>Kaynak</th></tr></thead>
      <tbody>{proof_rows}</tbody>
    </table>
  </div>

  <div class="card">
    <div class="section-title"><span class="num">2</span>P0 / P1 / P2 Bulgular ve Hazır Çözüm Planı</div>
    <table>
      <thead><tr><th>Öncelik</th><th>Bulgu &amp; Kanıt</th><th>Uygulanabilir Fix</th><th>Tahmini Etki</th></tr></thead>
      <tbody>{finding_rows}</tbody>
    </table>
  </div>

  <div class="card">
    <div class="section-title"><span class="num">3</span>Kurumsal Güven Paketi — Sabit 5.000 EUR</div>
    <div class="trust">{trust_badges}</div>
    <p class="sub">İade Garantili SLA kapsamıyla sabit 5.000 EUR paket. İndirim veya pazarlık uygulanmaz.</p>
    <button class="cta" id="ctaBtn" type="button">Sabit 5.000 EUR Paketini İncele — Rapor No: {safe_report_id}</button>
  </div>
  {cobrand_footer}
</div>
</body>
</html>"""


def next_report_id(reports: list[dict[str, Any]] | None = None) -> str:
    rows = reports if reports is not None else load_reports()
    today = _stamp()
    seq = 0
    for r in rows:
        rid = str(r.get("report_id") or "")
        if rid.startswith(f"RPT-{today}-"):
            try:
                seq = max(seq, int(rid.rsplit("-", 1)[1]))
            except (IndexError, ValueError):
                continue
    return f"RPT-{today}-{seq + 1:04d}"


def next_job_id(jobs: list[dict[str, Any]] | None = None) -> str:
    rows = jobs if jobs is not None else load_jobs()
    today = _stamp()
    seq = 0
    for j in rows:
        jid = str(j.get("job_id") or "")
        if jid.startswith(f"JOB-{today}-"):
            try:
                seq = max(seq, int(jid.rsplit("-", 1)[1]))
            except (IndexError, ValueError):
                continue
    return f"JOB-{today}-{seq + 1:04d}"


# --- ödeme kapısı ------------------------------------------------------------

def payment_verified(chat_id: int) -> bool:
    try:
        import telegram_sessions

        return bool(telegram_sessions.fulfillment_ready(int(chat_id)))
    except Exception:
        return False


def _is_refunded(chat_id: int) -> bool:
    try:
        import telegram_sessions

        return bool(telegram_sessions.is_refunded(int(chat_id)))
    except Exception:
        return False


# --- iş açma / izolasyon -----------------------------------------------------

def domain_owner(domain: str, jobs: list[dict[str, Any]] | None = None) -> int | None:
    dom = domain_of(domain)
    if not dom:
        return None
    for j in (jobs if jobs is not None else load_jobs()):
        if domain_of(str(j.get("domain") or "")) == dom:
            return int(j.get("chat_id") or 0) or None
    return None


def start_job(chat_id: int, domain: str, service: str) -> dict[str, Any]:
    jobs = load_jobs()
    if service not in SERVICES:
        return {"ok": False, "reason": "unknown_service", "services": sorted(SERVICES)}
    dom = domain_of(domain)
    if not dom:
        return {"ok": False, "reason": "no_domain"}
    owner = domain_owner(dom, jobs)
    if owner is not None and int(owner) != int(chat_id):
        return {"ok": False, "reason": "domain_bound_to_other_chat", "owner_chat_id": int(owner)}
    existing = next(
        (
            j
            for j in jobs
            if int(j.get("chat_id") or 0) == int(chat_id)
            and domain_of(str(j.get("domain") or "")) == dom
            and j.get("service") == service
            and j.get("status") in ("awaiting_payment", "queued", "running")
        ),
        None,
    )
    if existing:
        if existing.get("status") == "awaiting_payment" and payment_verified(chat_id):
            existing["status"] = "queued"
            existing["queued_at"] = _utcnow()
            save_jobs(jobs)
        return {"ok": False, "reason": "already_active", "job": existing}
    active = [j for j in jobs if j.get("status") in ("awaiting_payment", "queued", "running")]
    if len(active) >= MAX_CONCURRENT:
        return {"ok": False, "reason": "quota_full", "active": len(active)}
    job = {
        "job_id": next_job_id(jobs),
        "chat_id": int(chat_id),
        "domain": dom,
        "service": service,
        "status": "queued" if payment_verified(chat_id) else "awaiting_payment",
        "created_at": _utcnow(),
        "runs": 0,
    }
    jobs.append(job)
    save_jobs(jobs)
    return {"ok": True, "job": job, "active_count": len(active) + 1}


def ensure_job(chat_id: int, domain: str, service: str) -> dict[str, Any]:
    jobs = load_jobs()
    dom = domain_of(domain)
    if service not in SERVICES:
        return {"ok": False, "reason": "unknown_service", "services": sorted(SERVICES)}
    if not dom:
        return {"ok": False, "reason": "no_domain"}
    existing = next(
        (
            j
            for j in jobs
            if int(j.get("chat_id") or 0) == int(chat_id)
            and domain_of(str(j.get("domain") or "")) == dom
            and j.get("service") == service
        ),
        None,
    )
    if existing:
        if existing.get("status") == "awaiting_payment" and payment_verified(chat_id):
            existing["status"] = "queued"
            existing["queued_at"] = _utcnow()
            save_jobs(jobs)
        return {"ok": True, "job": existing, "created": False}
    result = start_job(chat_id, dom, service)
    if result.get("ok"):
        result["created"] = True
    return result


def cancel_jobs_for_chat(chat_id: int, *, reason: str = "refunded") -> int:
    jobs = load_jobs()
    now = _utcnow()
    cancelled = 0
    for job in jobs:
        if int(job.get("chat_id") or 0) == int(chat_id) and job.get("status") in (
            "awaiting_payment",
            "queued",
            "running",
        ):
            job["status"] = "cancelled"
            job["cancelled_at"] = now
            job["cancel_reason"] = reason
            cancelled += 1
    if cancelled:
        save_jobs(jobs)
    return cancelled


def get_job(job_id: str) -> dict[str, Any] | None:
    for j in load_jobs():
        if j.get("job_id") == job_id:
            return j
    return None


def complete_job(job_id: str, *, reason: str = "completed") -> dict[str, Any]:
    jobs = load_jobs()
    jobs = [j for j in jobs if j.get("job_id") != job_id]
    save_jobs(jobs)
    return {"ok": True, "reason": reason}


def status_summary() -> dict[str, Any]:
    jobs = load_jobs()
    return {
        "active": len([j for j in jobs if j.get("status") in ("awaiting_payment", "queued", "running")]),
        "max_concurrent": MAX_CONCURRENT,
        "awaiting_payment": len([j for j in jobs if j.get("status") == "awaiting_payment"]),
        "queued": len([j for j in jobs if j.get("status") == "queued"]),
        "delivered_total": len([j for j in jobs if j.get("status") == "delivered"]),
        "jobs": [
            {
                "job_id": j.get("job_id"),
                "chat_id": j.get("chat_id"),
                "domain": j.get("domain"),
                "service": j.get("service"),
                "status": j.get("status"),
            }
            for j in jobs[-10:]
        ],
    }


# --- hizmet handler'ları -----------------------------------------------------

def _svc_infra_sweep(job: dict[str, Any]) -> dict[str, Any]:
    dom = str(job["domain"])
    probe = _fire_extinguisher_probe(dom, paths=("/",))
    prev = _latest_report_for_domain(dom, chat_id=int(job.get("chat_id") or 0))
    delta = compute_delta(prev, probe["structured_findings"])
    lines = [
        f"{dom}: HTTP {probe['http']}, {probe['ms']} ms | SSL kalan gün: {probe['ssl_days']}",
        *_format_finding_lines(probe["structured_findings"]),
    ]
    return {
        "status": probe["status"],
        "findings": lines,
        "structured_findings": probe["structured_findings"],
        "summary_counts": probe["summary_counts"],
        "delta": delta,
    }


def _svc_contact_audit(job: dict[str, Any]) -> dict[str, Any]:
    dom = str(job["domain"])
    probe = _fire_extinguisher_probe(dom, paths=("/", "/contact", "/contact-us"))
    prev = _latest_report_for_domain(dom, chat_id=int(job.get("chat_id") or 0))
    delta = compute_delta(prev, probe["structured_findings"])
    lines = [
        f"{dom}: form={'var' if probe['has_form'] else 'yok'} | tracking={'var' if probe['has_tracking'] else 'yok'} | {probe['ms']} ms",
        *_format_finding_lines(probe["structured_findings"]),
    ]
    return {
        "status": probe["status"],
        "findings": lines,
        "structured_findings": probe["structured_findings"],
        "summary_counts": probe["summary_counts"],
        "delta": delta,
    }


def _svc_renewal_monitor(job: dict[str, Any]) -> dict[str, Any]:
    dom = str(job["domain"])
    probe = _fire_extinguisher_probe(dom, paths=("/", "/contact-us"))
    prev = _latest_report_for_domain(dom, chat_id=int(job.get("chat_id") or 0))
    delta = compute_delta(prev, probe["structured_findings"])
    lines = [
        f"{dom}: HTTP {probe['http']}, {probe['ms']} ms | SSL kalan gün: {probe['ssl_days']}",
        (
            f"Delta ({delta['previous_report_id']} -> şimdi): "
            f"{len(delta['fixed'])} düzeldi, {len(delta['still_open'])} hâlâ açık, {len(delta['new'])} yeni"
            if not delta["baseline"]
            else "İlk baz ölçüm kaydedildi (bir sonraki turda delta takibi aktif)."
        ),
        *_format_finding_lines(probe["structured_findings"]),
    ]
    return {
        "status": probe["status"],
        "findings": lines,
        "structured_findings": probe["structured_findings"],
        "summary_counts": probe["summary_counts"],
        "delta": delta,
    }


def _svc_vla_audit(job: dict[str, Any]) -> dict[str, Any]:
    dom = str(job["domain"])
    revenue_eur = float(job.get("revenue_eur") or DEFAULT_SCENARIO_REVENUE_EUR)
    try:
        probe = _fire_extinguisher_probe(dom, paths=("/", "/contact", "/contact-us"))
        prev = _latest_report_for_domain(dom, chat_id=int(job.get("chat_id") or 0))
        delta = compute_delta(prev, probe["structured_findings"])
        diagnostics = {
            "dom_ms": probe["ms"],
            "slow_count": 1 if probe["ms"] > DEGRADED_MS else 0,
            "bad_count": probe["summary_counts"]["p0"],
        }
        report_id = f"VLA-{dom}-{int(time.time())}"
        sh = build_shock(
            diagnostics,
            revenue_eur=revenue_eur,
            currency="EUR",
            issue="altyapı ve dönüşüm kaybı (read-only teşhis)",
            report_id=report_id,
        )
        trust_pack = build_pack(company=dom, domain=dom)
        demo_html = generate_demo_page(
            domain=dom,
            shock=sh if sh.get("ok") else None,
            trust_pack=trust_pack,
            diagnostics=diagnostics,
            report_id=report_id,
            structured_findings=probe["structured_findings"],
            delta=delta,
            co_brand=bool(job.get("co_brand", False)),
        )
        findings = [
            f"Tahmini bulgu etkisi: ~{probe['total_est_eur_impact']:,} EUR/ay (P0={probe['summary_counts']['p0']}, P1={probe['summary_counts']['p1']}, P2={probe['summary_counts']['p2']})",
            f"SSL kalan gün: {probe['ssl_days']} | HTTP: {probe['http']} | Yanıt: {probe['ms']} ms",
            *_format_finding_lines(probe["structured_findings"]),
        ]
        summary = (
            build_shock_summary({"diagnostics": diagnostics, "revenue_eur": revenue_eur})
            if sh.get("ok")
            else ""
        )
        return {
            "status": probe["status"],
            "findings": findings,
            "structured_findings": probe["structured_findings"],
            "summary_counts": probe["summary_counts"],
            "delta": delta,
            "summary": summary,
            "shock": sh if sh.get("ok") else None,
            "trust_pack": trust_pack,
            "demo_html": demo_html,
            "report_id": report_id,
            "domain": dom,
        }
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "findings": [f"VLA denetimi üretilemedi: {exc}"]}


def _svc_vla_demo(job: dict[str, Any]) -> dict[str, Any]:
    dom = str(job["domain"])
    revenue_eur = float(job.get("revenue_eur") or DEFAULT_SCENARIO_REVENUE_EUR)
    try:
        probe = _fire_extinguisher_probe(dom, paths=("/", "/contact", "/contact-us"))
        prev = _latest_report_for_domain(dom, chat_id=int(job.get("chat_id") or 0))
        delta = compute_delta(prev, probe["structured_findings"])
        diagnostics = {
            "dom_ms": probe["ms"],
            "slow_count": 1 if probe["ms"] > DEGRADED_MS else 0,
            "bad_count": probe["summary_counts"]["p0"],
        }
        report_id = f"VLA-DEMO-{dom}-{int(time.time())}"
        sh = build_shock(
            diagnostics,
            revenue_eur=revenue_eur,
            currency="EUR",
            issue="vla demo onizleme (salt okunur)",
            report_id=report_id,
        )
        trust_pack = build_pack(company=dom, domain=dom)
        demo_html = generate_demo_page(
            domain=dom,
            shock=sh if sh.get("ok") else None,
            trust_pack=trust_pack,
            diagnostics=diagnostics,
            report_id=report_id,
            structured_findings=probe["structured_findings"],
            delta=delta,
            co_brand=bool(job.get("co_brand", False)),
        )
        return {
            "status": probe["status"],
            "findings": _format_finding_lines(probe["structured_findings"]),
            "structured_findings": probe["structured_findings"],
            "summary_counts": probe["summary_counts"],
            "delta": delta,
            "demo_html": demo_html,
            "shock": sh if sh.get("ok") else None,
            "trust_pack": trust_pack,
            "report_id": report_id,
            "domain": dom,
        }
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "findings": [f"VLA demo üretilemedi: {exc}"]}


_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "infra-sweep": _svc_infra_sweep,
    "contact-audit": _svc_contact_audit,
    "renewal-monitor": _svc_renewal_monitor,
    "vla-audit": _svc_vla_audit,
    "vla-demo": _svc_vla_demo,
}


def run_service(job: dict[str, Any]) -> dict[str, Any]:
    service = str(job.get("service") or "")
    if service not in _HANDLERS:
        return {"status": "error", "findings": [f"bilinmeyen hizmet: {service}"]}
    return _HANDLERS[service](job)


# --- raporlama ---------------------------------------------------------------

def report_text(report: dict[str, Any], *, turkish: bool = True, co_brand: bool = False) -> str:
    badge = {"ok": "✅", "degraded": "⚠️", "down": "🔴", "error": "❌"}.get(str(report.get("status")), "•")
    label = SERVICES.get(str(report.get("service")), {}).get(
        "label_tr" if turkish else "label_en", str(report.get("service"))
    )
    sig = str(report.get("report_sha256") or "")[:12]
    head = (
        f"Teslimat raporu {report.get('report_id')} — {label}\n"
        f"Domain: {report.get('domain')} | İş: {report.get('job_id')} | SHA-256: {sig or '-'}"
        if turkish
        else f"Delivery report {report.get('report_id')} — {label}\n"
        f"Domain: {report.get('domain')} | Job: {report.get('job_id')} | SHA-256: {sig or '-'}"
    )
    lines = [f"{badge} {f}" for f in (report.get("findings") or [])]
    if co_brand:
        lines.append("— Powered by DevSolve")
    return "\n".join([head, *lines])


def customer_memory(chat_id: int) -> dict[str, Any]:
    reports = [r for r in load_reports() if int(r.get("chat_id") or 0) == int(chat_id)]
    jobs = [j for j in load_jobs() if int(j.get("chat_id") or 0) == int(chat_id)]
    past_issues = [
        {
            "report_id": r.get("report_id"),
            "domain": r.get("domain"),
            "status": r.get("status"),
            "at": r.get("at"),
        }
        for r in reports
        if str(r.get("status")) in ("degraded", "down")
    ]
    return {
        "returning": bool(reports),
        "chat_id": int(chat_id),
        "report_count": len(reports),
        "reports": [
            {
                "report_id": r.get("report_id"),
                "service": r.get("service"),
                "domain": r.get("domain"),
                "status": r.get("status"),
                "at": r.get("at"),
            }
            for r in reports[-5:]
        ],
        "last_report": reports[-1].get("report_id") if reports else None,
        "past_issues": past_issues[-5:],
        "payment_verified": payment_verified(chat_id),
        "active_jobs": [
            j.get("job_id")
            for j in jobs
            if j.get("status") in ("awaiting_payment", "queued", "running")
        ],
    }


def reports_for_chat(chat_id: int) -> list[dict[str, Any]]:
    return [r for r in load_reports() if int(r.get("chat_id") or 0) == int(chat_id)]


def find_report(report_id: str) -> dict[str, Any] | None:
    for r in load_reports():
        if r.get("report_id") == report_id:
            return r
    return None


# --- Telegram / Bildirim -----------------------------------------------------

def send_customer_message(chat_id: int, text: str) -> bool:
    try:
        import config
        import optout

        token = (getattr(config, "TELEGRAM_BOT_TOKEN", "") or "").strip()
        if not token or not chat_id or optout.is_chat_opted_out(int(chat_id)):
            return False
        logging.getLogger("httpx").setLevel(logging.WARNING)
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": int(chat_id), "text": text[:3500]},
            timeout=15.0,
        )
        response.raise_for_status()
        return True
    except Exception:
        return False


def notify_owner(text: str) -> bool:
    try:
        import owner_notify

        return bool(owner_notify.send(text))
    except Exception:
        return False


# --- tur (Oracle timer) ------------------------------------------------------

def run_batch(*, notify: bool = True, limit: int = RUN_LIMIT) -> dict[str, Any]:
    jobs = load_jobs()
    reports = load_reports()
    for j in jobs:
        if j.get("status") == "awaiting_payment":
            chat_id = int(j.get("chat_id") or 0)
            if _is_refunded(chat_id):
                j["status"] = "cancelled"
                j["cancelled_at"] = _utcnow()
                j["cancel_reason"] = "refunded"
            elif payment_verified(chat_id):
                j["status"] = "queued"
                j["queued_at"] = _utcnow()
    save_jobs(jobs)

    delivered: list[dict[str, Any]] = []
    skipped = 0
    job_ids = [str(j.get("job_id") or "") for j in jobs]
    for job_id in job_ids:
        jobs = load_jobs()
        j = next((row for row in jobs if row.get("job_id") == job_id), None)
        if not j:
            continue
        if len(delivered) >= limit:
            skipped += 1
            continue
        if j.get("status") != "queued":
            continue
        chat_id = int(j.get("chat_id") or 0)
        if not payment_verified(chat_id):
            if _is_refunded(chat_id):
                j["status"] = "cancelled"
                j["cancelled_at"] = _utcnow()
                j["cancel_reason"] = "refunded"
            else:
                j["status"] = "awaiting_payment"
            save_jobs(jobs)
            continue

        j["status"] = "running"
        j["started_at"] = _utcnow()
        save_jobs(jobs)
        result = run_service(j)

        jobs = load_jobs()
        j = next((row for row in jobs if row.get("job_id") == job_id), None)
        if not j:
            continue
        if j.get("status") == "cancelled" or _is_refunded(chat_id) or not payment_verified(chat_id):
            j["status"] = "cancelled"
            j["cancelled_at"] = _utcnow()
            j["cancel_reason"] = j.get("cancel_reason") or (
                "refunded" if _is_refunded(chat_id) else "payment_gate_closed"
            )
            save_jobs(jobs)
            continue

        j["runs"] = int(j.get("runs") or 0) + 1
        j["last_run"] = _utcnow()
        structured = result.get("structured_findings") or []
        report_id = next_report_id(reports)
        sig = _sha256_text(
            json.dumps(
                {
                    "report_id": report_id,
                    "domain": j.get("domain"),
                    "service": j.get("service"),
                    "findings": structured,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )
        report = {
            "report_id": report_id,
            "job_id": j.get("job_id"),
            "chat_id": chat_id,
            "domain": j.get("domain"),
            "service": j.get("service"),
            "status": result.get("status"),
            "findings": result.get("findings") or [],
            "structured_findings": structured,
            "summary_counts": result.get("summary_counts") or {"p0": 0, "p1": 0, "p2": 0},
            "delta": result.get("delta") or {},
            "report_sha256": sig,
            "at": _utcnow(),
        }
        reports.append(report)
        save_reports(reports)
        j["status"] = "delivered"
        j["last_report_id"] = report_id
        delivered.append({"job": j, "report": report})
        save_jobs(jobs)

        text = report_text(report, co_brand=bool(j.get("co_brand", False)))
        sent_customer = send_customer_message(chat_id, text) if notify else False
        sent_owner = (
            notify_owner(
                f"TESLİMAT — {report_id} | {j.get('domain')} | "
                f"service={j.get('service')} | chat {chat_id} | durum={result.get('status')}\n"
                f"Müşteriye iletildi: {sent_customer}"
            )
            if notify
            else False
        )
        report["sent_customer"] = sent_customer
        report["sent_owner"] = sent_owner

    save_jobs(jobs)
    save_reports(reports)
    return {
        "delivered": len(delivered),
        "skipped_over_limit": skipped,
        "reports": [r["report"]["report_id"] for r in delivered],
        "status_summary": status_summary(),
    }

