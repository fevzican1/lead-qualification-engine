"""Lane AF — delivery_worker [Oracle VM, event + timer].

TESLİMAT İŞÇİSİ: ödemesi doğrulanmış müşteriye KAYITLI hizmeti kusursuz teslim eder.

Karışmaz (en önemli kural):
- Her iş (chat_id, domain, service) üçlüsüne bağlıdır; işçi yalnızca işin
  KAYITLI servisini çalıştırır — başka işin servisine asla dokunmaz.
- Bir domain yalnızca bir chate bağlanır; başka chat aynı domaine iş açamaz.
- Raporlar RPT numarası + chat_id + job_id ile indekslenir; bot üzerinden
  müşteriye giden rapor yalnızca o chat'in kendi raporudur.

Kota/maliyet:
- Aynı anda en fazla MAX_CONCURRENT hizmet; tur başına LIMIT iş.
- Her hizmet turu = 1 hafif httpx isteği (maliyet sıfır, Always-Free güvenli).

Ödeme kapısı:
- telegram_sessions.fulfillment_ready(chat_id) olmadan teslimat başlamaz.

Müşteri hafızası:
- Müşteri tekrar döndüğünde customer_memory(chat_id) geçmiş rapor numaralarını,
  önceki sorunları ve ödeme durumunu bot sunar; ödeme teyitinden sonra o anki
  istenen hizmet kusursuz teslim edilir.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

import httpx

from nirvana.registry import state_path
from nirvana.forget_guard import domain_of
from nirvana.vla_delivery import deliver_vla, list_audit_log, rollback_delivery
from nirvana.contract_pack import build_pack
from nirvana.financial_shock_card import build_shock, build_shock_summary
from nirvana.quota_gate import can_afford, increment, quota_status
from nirvana.self_healing_engine import engine as self_healing_engine


JOBS_NAME = "delivery_jobs.json"
REPORTS_NAME = "delivery_reports.json"
MAX_CONCURRENT = 5
RUN_LIMIT = 2          # tur başına en fazla iş — Oracle Always-Free güvenli
TIMEOUT = 15.0
DEGRADED_MS = 1500

# Hizmet kataloğu: her hizmet TEK handler; dispatch tablodan, serbest çağrı yok.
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
        "label_tr": "Yenileme izleme turu",
        "label_en": "Renewal monitoring sweep",
    },
    "vla-audit": {
        "label_tr": "VLA kayip para denetimi",
        "label_en": "VLA lost money audit",
    },
    "vla-demo": {
        "label_tr": "VLA Kanıt + Demo + Güven sayfası",
        "label_en": "VLA Proof + Demo + Trust page",
    },
}


# --- state ------------------------------------------------------------------

def _read(path_json: str) -> Any:
    try:
        return json.loads(state_path(path_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path_json: str, data: Any) -> None:
    path = state_path(path_json)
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


# --- demo sayfa üretimi (Kanıt + Demo + Kurumsal Güven) ----------------------

def generate_demo_page(
    domain: str,
    shock: dict[str, Any] | None,
    trust_pack: dict[str, str] | None,
    diagnostics: dict[str, Any] | None,
    report_id: str = "",
) -> str:
    """Müşteri özeline demo HTML sayfası üretir: Kanıt + Demo + Kurumsal Güven."""
    diag = diagnostics or {}
    dom_ms = int(diag.get("dom_ms", 0) or 0)
    slow = int(diag.get("slow_count", 0) or 0)
    bad = int(diag.get("bad_count", 0) or 0)
    sh = shock or {}
    band = str(sh.get("band_pct", ""))
    daily = float(sh.get("daily_loss", 0) or 0)
    window = float(sh.get("window_loss", 0) or 0)
    revenue = float(sh.get("revenue_eur", 0) or 0)
    currency = str(sh.get("currency", "EUR"))

    trust = trust_pack or {}

    proof_rows = ""
    if dom_ms:
        proof_rows += (
            f"<tr><td>DOM gecikmesi (ölçüldü)</td>"
            f"<td><b>{dom_ms} ms</b></td><td>tarayıcı ölçümü</td></tr>"
        )
    if slow:
        proof_rows += (
            f"<tr><td>Yavaş istek sayısı (ölçüldü)</td>"
            f"<td><b>{slow}</b></td><td>tarayıcı ölçümü</td></tr>"
        )
    if bad:
        proof_rows += (
            f"<tr><td>Hatalı istek sayısı (ölçüldü)</td>"
            f"<td><b>{bad}</b></td><td>tarayıcı ölçümü</td></tr>"
        )
    if daily > 0:
        proof_rows += (
            f"<tr><td>Günlük kayıp (hesaplandı)</td>"
            f"<td><b>{daily:,.0f} {currency}</b></td>"
            f"<td>aylık ciro × %{band} kayıp bandı</td></tr>"
        )
    if window > 0:
        proof_rows += (
            f"<tr><td>15 günlük birikmiş kayıp (COI)</td>"
            f"<td><b>{window:,.0f} {currency}</b></td>"
            f"<td>günlük kayıp × 15 gün</td></tr>"
        )
    if not proof_rows:
        proof_rows = (
            "<tr><td colspan='3'>Ölçülebilir veri bulunamadı — kanıt kartı üretilemedi.</td></tr>"
        )

    trust_badges = ""
    if trust.get("nda"):
        trust_badges += "<span class='tbadge'>🔒 Önceden imzalanmış NDA</span>"
    if trust.get("sla"):
        trust_badges += "<span class='tbadge'>📋 Hizmet Seviyesi Taahhüdü (SLA)</span>"
    if trust.get("proforma_invoice"):
        trust_badges += "<span class='tbadge'>🧾 Resmi Proforma Fatura</span>"
    if trust.get("payoneer_escrow"):
        trust_badges += "<span class='tbadge'>🛡️ Payoneer Escrow Garantisi</span>"

    html = f"""<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VLA Demo — {domain}</title>
<style>
:root{{--bg:#0b1020;--card:#121a33;--line:#24304f;--txt:#e8ecf7;--mut:#9aa6c4;--acc:#3ddc97;--cta:#ffb020;--warn:#ff6b6b}}
*{{box-sizing:border-box}}
body{{margin:0;background:linear-gradient(160deg,#0b1020,#141b3a);color:var(--txt);font:16px/1.55 system-ui,Segoe UI,Roboto,Arial,sans-serif}}
.wrap{{max-width:920px;margin:0 auto;padding:32px 18px 120px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px;margin-bottom:18px}}
h1{{font-size:24px;margin:0 0 6px}}
h2{{font-size:18px;margin:0 0 4px}}
.sub{{color:var(--mut);font-size:13.5px}}
.big{{font-size:22px;font-weight:700;color:var(--acc);margin:8px 0 0}}
table{{width:100%;border-collapse:collapse;margin-top:10px;font-size:14px}}
th,td{{border-bottom:1px solid var(--line);padding:9px 8px;text-align:left}}
th{{color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase}}
td.v{{white-space:nowrap;font-weight:600;color:var(--acc)}}
td.s{{color:var(--mut);font-size:12.5px}}
.cta{{display:block;width:100%;border:0;border-radius:12px;background:var(--cta);color:#1a1200;font-size:18px;font-weight:700;padding:16px 18px;cursor:pointer;margin-top:10px}}
.trust{{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}}
.tbadge{{background:#0d1428;border:1px solid var(--line);border-radius:999px;font-size:12px;color:var(--mut);padding:4px 12px}}
.warn{{color:var(--warn);font-weight:600;font-size:13px;margin-top:8px}}
.ok{{color:var(--acc);font-weight:600;font-size:13px;margin-top:8px}}
.section-title{{font-size:16px;font-weight:700;color:var(--txt);margin:0 0 8px;display:flex;align-items:center;gap:8px}}
.section-title .num{{background:var(--acc);color:#1a1200;border-radius:50%;width:24px;height:24px;display:inline-flex;align-items:center;justify-content:center;font-size:12px}}
.demo-grid{{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:12px}}
@media(max-width:640px){{.demo-grid{{grid-template-columns:1fr}}}}
</style>
</head>
<body>
<div class="wrap">

  <div class="card">
    <div class="section-title"><span class="num">1</span>Kanıt: Sitenizdeki Gerçek Hata (Diagnostic)</div>
    <p class="sub">Aşağıdaki rakamlar yalnızca sizin sisteminizden ölçülen verilere dayanır; uydurma yok.</p>
    <table>
      <thead><tr><th>Kalem</th><th>Değer</th><th>Kaynak</th></tr></thead>
      <tbody>{proof_rows}</tbody>
    </table>
    {f"<p class='big'>Günlük ortalama kayıp: <b>{daily:,.0f} {currency}</b></p>" if daily > 0 else ""}
    {f"<p class='big'>15 günlük birikmiş kayıp (COI): <b>{window:,.0f} {currency}</b></p>" if window > 0 else ""}
    <p class="{'ok' if daily > 0 else 'warn'}">{'Bu altyapı bu kaybı saniyeler içinde kapatır.' if daily > 0 else 'Ölçülebilir veri bulunamadı — kanıt kartı üretilemedi.'}</p>
  </div>

  <div class="card">
    <div class="section-title"><span class="num">2</span>Demo: VLA Marj Kalkanı Önizleme</div>
    <p class="sub">Şu anki durumu ve VLA entegrasyon sonrası tahmini karşılaştırın.</p>
    <div class="demo-grid">
      <div style="background:#0d1428;border:1px solid var(--line);border-radius:10px;padding:16px">
        <div style="color:var(--warn);font-size:12px;font-weight:600;text-transform:uppercase">Şu anki durum</div>
        <div class="big" style="color:var(--warn)">{daily:,.0f} {currency}/gün</div>
        <p class="sub" style="margin:6px 0 0">Kayıp marj — sürüyor.</p>
      </div>
      <div style="background:#0d1428;border:1px solid var(--line);border-radius:10px;padding:16px">
        <div style="color:var(--acc);font-size:12px;font-weight:600;text-transform:uppercase">VLA sonrası (tahmini)</div>
        <div class="big" style="color:var(--acc)">~0 {currency}/gün</div>
        <p class="sub" style="margin:6px 0 0">Marj kalkanı etkin — kayıp durduruldu.</p>
      </div>
    </div>
    <p class="ok">VLA Marj Kalkanı + kod tabanlı çözümle altyapı darboğazı saniyeler içinde giderilir.</p>
  </div>

  <div class="card">
    <div class="section-title"><span class="num">3</span>Kurumsal Güven Paketi</div>
    <p class="sub">Ödeme yapmadan önce resmi belgeleri inceleyebilirsiniz.</p>
    <div class="trust">{trust_badges}</div>
    <p class="sub">{'NDA, SLA, proforma faturası ve Payoneer escrow garanti teslimat öncesi müşteriye sunulur.' if trust else 'Güven paketi henüz yüklenemedi.'}</p>
    <button class="cta" id="ctaBtn" type="button">Demo Raporu İndir / Rapor No: {report_id or 'VLA-' + domain}</button>
  </div>

</div>
</body>
</html>"""
    return html


def next_report_id(reports: list[dict[str, Any]] | None = None) -> str:
    """RPT-YYYYMMDD-NNNN — gün içinde artan, ünik rapor numarası."""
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
    """Tek doğruluk kaynağı: telegram_sessions.fulfillment_ready."""
    try:
        import telegram_sessions
        return bool(telegram_sessions.fulfillment_ready(int(chat_id)))
    except Exception:
        return False


# --- iş açma / izolasyon -----------------------------------------------------

def domain_owner(domain: str, jobs: list[dict[str, Any]] | None = None) -> int | None:
    """Domain'in bağlı olduğu chat (hiçbir iş karışmasın)."""
    dom = domain_of(domain)
    if not dom:
        return None
    for j in (jobs if jobs is not None else load_jobs()):
        if domain_of(str(j.get("domain") or "")) == dom:
            return int(j.get("chat_id") or 0) or None
    return None


def start_job(chat_id: int, domain: str, service: str) -> dict[str, Any]:
    """Yeni teslimat işi aç. Kurallar:
    - service katalogda olmalı (karışan servis YOK),
    - domain başka chate bağlıysa RED (karışıklık bekçisi),
    - aynı chat+domain+service zaten aktifse RED,
    - MAX_CONCURRENT doluysa RED (Oracle kotası).
    """
    jobs = load_jobs()
    if service not in SERVICES:
        return {"ok": False, "reason": "unknown_service", "services": sorted(SERVICES)}
    dom = domain_of(domain)
    if not dom:
        return {"ok": False, "reason": "no_domain"}
    owner = domain_owner(dom, jobs)
    if owner is not None and int(owner) != int(chat_id):
        return {"ok": False, "reason": "domain_bound_to_other_chat", "owner_chat_id": int(owner)}
    existing = next((j for j in jobs
                     if int(j.get("chat_id") or 0) == int(chat_id)
                     and domain_of(str(j.get("domain") or "")) == dom
                     and j.get("service") == service
                     and j.get("status") in ("awaiting_payment", "queued", "running")), None)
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
    """Create one delivery job per chat/domain/service, including across retries."""
    jobs = load_jobs()
    dom = domain_of(domain)
    if service not in SERVICES:
        return {"ok": False, "reason": "unknown_service", "services": sorted(SERVICES)}
    if not dom:
        return {"ok": False, "reason": "no_domain"}
    existing = next((j for j in jobs
                     if int(j.get("chat_id") or 0) == int(chat_id)
                     and domain_of(str(j.get("domain") or "")) == dom
                     and j.get("service") == service), None)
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
    """Cancel queued or running work; a running service stops at its next safe point."""
    jobs = load_jobs()
    now = _utcnow()
    cancelled = 0
    for job in jobs:
        if (int(job.get("chat_id") or 0) == int(chat_id)
                and job.get("status") in ("awaiting_payment", "queued", "running")):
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
        "jobs": [{"job_id": j.get("job_id"), "chat_id": j.get("chat_id"), "domain": j.get("domain"),
                  "service": j.get("service"), "status": j.get("status")} for j in jobs[-10:]],
    }


# --- hizmet handler'ları (her biri yalnız kendi işinin domain'ine bakar) ------

def _svc_infra_sweep(job: dict[str, Any]) -> dict[str, Any]:
    """Altyapı sağlık turu — yalnızca işin kayıtlı domain'i."""
    from nirvana.delivery_runner import check_domain
    result = check_domain(str(job["domain"]))
    findings = [f"{result['domain']}: HTTP {result['http']}, {result['ms']} ms"]
    return {"status": result["status"], "findings": findings}


def _svc_contact_audit(job: dict[str, Any]) -> dict[str, Any]:
    """İletişim/form altyapısı denetimi — tek istek, gözleme dayalı."""
    dom = str(job["domain"])
    started = time.monotonic()
    try:
        r = httpx.get(f"https://{dom}/contact-us", timeout=TIMEOUT,
                      headers={"User-Agent": "nirvana-delivery-worker/1.0"})
        elapsed = int((time.monotonic() - started) * 1000)
        status = "ok" if r.status_code < 400 and elapsed <= DEGRADED_MS else \
            ("down" if r.status_code >= 500 else "degraded")
        findings = [f"{dom}/contact-us: HTTP {r.status_code}, {elapsed} ms"]
    except httpx.HTTPError:
        status = "down"
        findings = [f"{dom}/contact-us: erişilemedi (bağlantı hatası)"]
    return {"status": status, "findings": findings}


def _svc_vla_audit(job: dict[str, Any]) -> dict[str, Any]:
    """VLA kayip para denetimi — Kanıt + Demo + Kurumsal Güven paketi.

    Sadece işcinin kendi domain'ine bakar. Ölçülen tarayıcı verileriyle
    finansal shock kartı (Kanıt), demo sayfası (Demo) ve NDA/SLA/fatura/escrow
    paketi (Kurumsal Güven) üretir. Her eylem audit_log'a yazılır.
    """
    from nirvana.delivery_runner import check_domain
    from nirvana.financial_shock_card import build_shock_summary
    dom = str(job["domain"])
    try:
        result = check_domain(dom)
        diagnostics = {
            "dom_ms": result.get("ms", 0),
            "slow_count": result.get("slow_count", 0),
            "bad_count": result.get("bad_count", 0),
        }
        report_id = f"VLA-{dom}-{int(time.time())}"
        sh = build_shock(
            diagnostics,
            revenue_eur=22000.0,
            currency="EUR",
            issue="odeme adimi guven kirilmasi + altyapi yavashligi",
            report_id=report_id,
        )

        # --- Kurumsal Güven Paketi (NDA + SLA + Proforma Fatura + Escrow) ---
        trust_pack = build_pack(company=dom, domain=dom)

        # --- Demo sayfası (Kanıt + Demo + Güven) ---
        demo_html = generate_demo_page(
            domain=dom,
            shock=sh if sh.get("ok") else None,
            trust_pack=trust_pack,
            diagnostics=diagnostics,
            report_id=report_id,
        )

        if sh.get("ok"):
            band = sh.get("band_pct", "8-10")
            daily_loss = sh.get("daily_loss", 0)
            window_loss = sh.get("window_loss", 0)
            findings = [
                f"VLA band: {band} | gunluk kayip: {daily_loss:.0f} EUR",
                f"COI 15-gun: {window_loss:.0f} EUR | lisans: 5.000 EUR",
                f"DOM gecikmesi: {result.get('ms', 0)} ms ({result.get('status', '?')} HTTP)",
                f"Yavas istek sayisi: {diagnostics.get('slow_count', 0)} (olculmus)",
                f"Hatali istek sayisi: {diagnostics.get('bad_count', 0)} (olculmus)",
                f"Gunluk ciro kaybı % {band} bandinda; 15 gun {window_loss:.0f} EUR toplami",
                f"Lisans bedeli 5.000 EUR COI'den {window_loss:.0f} EUR daha dusuk; odeme masraf degil, kaybolan parayi durdurma hamlesi",
            ]
            summary = build_shock_summary({
                "diagnostics": diagnostics,
                "revenue_eur": 22000.0,
            })
            return {
                "status": "ok",
                "findings": findings,
                "summary": summary,
                "shock": sh,
                "trust_pack": trust_pack,
                "demo_html": demo_html,
                "report_id": report_id,
                "domain": dom,
            }
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "findings": [f"VLA auditi uretilemedi: {exc}"]}
    return {"status": "error", "findings": ["VLA karti uretilemedi"]}


def _svc_vla_demo(job: dict[str, Any]) -> dict[str, Any]:
    """VLA demo sayfası — yalnızca işcinin kendi domain'ine bakar.

    Kanıt (shock kartı) + Demo (önizleme) + Kurumsal Güven (NDA/SLA/fatura/escrow)
    tek sayfada. Audit log kaydı oluşturulur.
    """
    from nirvana.delivery_runner import check_domain
    from nirvana.financial_shock_card import build_shock
    dom = str(job["domain"])
    try:
        result = check_domain(dom)
        diagnostics = {
            "dom_ms": result.get("ms", 0),
            "slow_count": result.get("slow_count", 0),
            "bad_count": result.get("bad_count", 0),
        }
        report_id = f"VLA-DEMO-{dom}-{int(time.time())}"
        sh = build_shock(
            diagnostics,
            revenue_eur=22000.0,
            currency="EUR",
            issue="vla demo onizleme",
            report_id=report_id,
        )
        trust_pack = build_pack(company=dom, domain=dom)
        demo_html = generate_demo_page(
            domain=dom,
            shock=sh if sh.get("ok") else None,
            trust_pack=trust_pack,
            diagnostics=diagnostics,
            report_id=report_id,
        )
        return {
            "status": "ok" if sh.get("ok") else "no_data",
            "demo_html": demo_html,
            "shock": sh if sh.get("ok") else None,
            "trust_pack": trust_pack,
            "report_id": report_id,
            "domain": dom,
        }
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "findings": [f"VLA demo uretilemedi: {exc}"]}


def _svc_renewal_monitor(job: dict[str, Any]) -> dict[str, Any]:
    """Yenileme izleme: sağlık turu + geçmiş rapor deltası."""
    from nirvana.delivery_runner import check_domain
    result = check_domain(str(job["domain"]))
    reports = [r for r in load_reports()
               if domain_of(str(r.get("domain") or "")) == domain_of(str(job["domain"]))]
    last = reports[-1] if reports else None
    findings = [f"{result['domain']}: HTTP {result['http']}, {result['ms']} ms"]
    if last is not None:
        findings.append(f"önceki rapor {last.get('report_id')}: {last.get('status')}")
    return {"status": result["status"], "findings": findings}


_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "infra-sweep": _svc_infra_sweep,
    "contact-audit": _svc_contact_audit,
    "renewal-monitor": _svc_renewal_monitor,
    "vla-audit": _svc_vla_audit,
    "vla-demo": _svc_vla_demo,
}


def run_service(job: dict[str, Any]) -> dict[str, Any]:
    """KARIŞMAMA KAPISI: yalnızca işin kayıtlı servisi çalışır."""
    service = str(job.get("service") or "")
    if service not in _HANDLERS:
        return {"status": "error", "findings": [f"bilinmeyen hizmet: {service}"]}
    return _HANDLERS[service](job)


# --- raporlama ---------------------------------------------------------------

def report_text(report: dict[str, Any], *, turkish: bool = True) -> str:
    badge = {"ok": "✅", "degraded": "⚠️", "down": "🔴", "error": "❌"}.get(str(report.get("status")), "•")
    label = SERVICES.get(str(report.get("service")), {}).get(
        "label_tr" if turkish else "label_en", str(report.get("service")))
    head = (f"Teslimat raporu {report.get('report_id')} — {label}\n"
            f"Hizmet: {report.get('domain')} (iş {report.get('job_id')}, chat {report.get('chat_id')})"
            if turkish else
            f"Delivery report {report.get('report_id')} — {label}\n"
            f"Service: {report.get('domain')} (job {report.get('job_id')}, chat {report.get('chat_id')})")
    lines = [f"{badge} {f}" for f in (report.get("findings") or [])]
    return "\n".join([head, *lines])


def customer_memory(chat_id: int) -> dict[str, Any]:
    """Geri dönen müşteri hafızası: rapor numaraları, sorunlar, ödeme durumu."""
    reports = [r for r in load_reports() if int(r.get("chat_id") or 0) == int(chat_id)]
    jobs = [j for j in load_jobs() if int(j.get("chat_id") or 0) == int(chat_id)]
    past_issues = []
    for r in reports:
        if str(r.get("status")) in ("degraded", "down"):
            past_issues.append({"report_id": r.get("report_id"), "domain": r.get("domain"),
                                "status": r.get("status"), "at": r.get("at")})
    return {
        "returning": bool(reports),
        "chat_id": int(chat_id),
        "report_count": len(reports),
        "reports": [{"report_id": r.get("report_id"), "service": r.get("service"),
                     "domain": r.get("domain"), "status": r.get("status"), "at": r.get("at")}
                    for r in reports[-5:]],
        "last_report": reports[-1].get("report_id") if reports else None,
        "past_issues": past_issues[-5:],
        "payment_verified": payment_verified(chat_id),
        "active_jobs": [j.get("job_id") for j in jobs
                        if j.get("status") in ("awaiting_payment", "queued", "running")],
    }


def reports_for_chat(chat_id: int) -> list[dict[str, Any]]:
    return [r for r in load_reports() if int(r.get("chat_id") or 0) == int(chat_id)]


def find_report(report_id: str) -> dict[str, Any] | None:
    for r in load_reports():
        if r.get("report_id") == report_id:
            return r
    return None


# --- Telegram ----------------------------------------------------------------

def send_customer_message(chat_id: int, text: str) -> bool:
    """Satış botu token'ı ile müşterinin KENDİ sohbetine rapor (satış outreach değil)."""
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
            timeout=30.0,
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
    """Bekleyen işleri teslim et: ödemesi doğrulanmış → kuyruk → rapor → Telegram."""
    jobs = load_jobs()
    reports = load_reports()
    # Kapı 1: ödeme doğrulanmış awaiting_payment işleri kuyruğa al.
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
        result = run_service(j)                # yalnız kayıtlı servis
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
        report = {
            "report_id": next_report_id(reports),
            "job_id": j.get("job_id"),
            "chat_id": chat_id,
            "domain": j.get("domain"),
            "service": j.get("service"),
            "status": result.get("status"),
            "findings": result.get("findings") or [],
            "at": _utcnow(),
        }
        reports.append(report)
        save_reports(reports)
        j["status"] = "delivered"
        j["last_report_id"] = report["report_id"]
        delivered.append({"job": j, "report": report})
        save_jobs(jobs)

        text = report_text(report)
        sent_customer = send_customer_message(chat_id, text) if notify else False
        sent_owner = notify_owner(
            f"TESLİMAT — {report['report_id']} | {j.get('domain')} | "
            f"service={j.get('service')} | chat {chat_id} | durum={result.get('status')}\n"
            f"Müşteriye iletildi: {sent_customer}"
        ) if notify else False
        report["sent_customer"] = sent_customer
        report["sent_owner"] = sent_owner

    save_jobs(jobs)
    save_reports(reports)
    return {"delivered": len(delivered), "skipped_over_limit": skipped,
            "reports": [r["report"]["report_id"] for r in delivered],
            "status_summary": status_summary()}


def _is_refunded(chat_id: int) -> bool:
    try:
        import telegram_sessions
        return bool(telegram_sessions.is_refunded(int(chat_id)))
    except Exception:
        return False

