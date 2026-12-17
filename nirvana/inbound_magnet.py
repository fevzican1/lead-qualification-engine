"""
Zero-Starvation Precision Outbound 100 + Oracle Bot Koruması (inbound_magnet.py).

Küresel görünürlük (pSEO, GEO, IndexNow, llms.txt) Oracle sunucu kaynaklarını
tüketmemesi için tamamen devre dışı bırakılmıştır.

Bu modül şunları sağlar:
  1. Oracle Bot Koruması: `robots.txt` (`Disallow: /`) ile tüm arama ve AI botlarını engelleme.
  2. Rolling Buffer & Priority Queue: Günlük 100 kotasının 3x-5x fazlası (300-500)
     gerçek kanıtlı (`EvidenceGate`) adayı arka planda tamponlayıp, finansal kaybı
     en yüksek ilk 100 şirketi seçme (sıfır müşteri kıtlığı).
  3. Küresel Zaman Dilimi Rotasyonu: Avrupa, ABD, İngiltere, DACH, MENA ve APAC
     pazarlarını yerel mesai saatine göre önceliklendirme.
  4. Tekrar Sipariş Köprüsü (`repeat_order_handoff`): Ödeme yapmış memnun müşterilerin
     yeni taleplerini günlük 100 outbound kotasını tüketmeden aynı Payoneer 5.000 EUR
     + Webchat + VLA hattına bağlama.
  5. Geriye dönük uyumluluk: Eski pSEO/GEO/IndexNow fonksiyonları çağrılsa bile
     hiçbir dosya/istek üretmeden `disabled` döner.
"""

from __future__ import annotations

import hashlib
import heapq
import hmac
import json
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from nirvana.evidence_gate import create_evidence, save_evidence
from nirvana.financial_shock_card import build_shock, build_shock_summary
from nirvana.quota_gate import DAILY_PRECISION_TARGET_LIMIT, can_afford, increment
from nirvana.registry import state_path
from nirvana.stage_machine import TenantState, machine as stage_machine

logger = logging.getLogger(__name__)

STATE_NAME = "outbound_precision_pool.json"
REPEAT_ORIGIN = "REPEAT_CUSTOMER"
OUTBOUND_ORIGIN = "PRECISION_OUTBOUND_100"
ROLLING_BUFFER_MULTIPLIER = 4  # 100 * 4 = 400 aday tampon


# Küresel B2B pazarları ve UTC ofsetleri (yerel mesai saati 09:00-17:00 penceresi)
GLOBAL_MARKETS: list[dict[str, Any]] = [
    {"region": "TR_MENA", "countries": ["TR", "AE", "SA"], "utc_offset": 3},
    {"region": "EU_DACH", "countries": ["DE", "AT", "CH", "NL", "FR"], "utc_offset": 1},
    {"region": "UK", "countries": ["GB", "IE"], "utc_offset": 0},
    {"region": "US_EAST", "countries": ["US", "CA"], "utc_offset": -5},
    {"region": "APAC", "countries": ["SG", "AU", "JP"], "utc_offset": 8},
]


@dataclass
class QualifiedCandidate:
    tenant_id: str
    domain: str
    sector: str
    country: str
    utc_offset: int
    evidence_id: str
    sha256: str
    daily_loss_eur: float
    window_loss_eur: float
    priority_score: float
    diagnostics: dict[str, Any]
    revenue_eur: float
    origin: str = OUTBOUND_ORIGIN
    status: str = "QUEUED"  # QUEUED | DISPATCHED | DEFERRED_QUOTA | REJECTED_INSUFFICIENT_EVIDENCE
    diagnostic_url: str | None = None
    demo_url: str | None = None
    webchat_token: str | None = None
    created_at: str = field(
        default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    )


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"pool": {}, "dispatched": {}, "repeat_orders": {}}


def _save_state(state: dict[str, Any]) -> None:
    try:
        p = state_path(STATE_NAME)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        # Windows-safe atomic replace: fall back to direct write if locked.
        try:
            tmp.replace(p)
        except OSError:
            p.write_text(
                json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
    except OSError as exc:
        logger.warning("State save failed: %s", exc)


def _hmac_secret() -> str:
    secret = os.getenv("TENANT_STAGE_HMAC_SECRET", "").strip()
    if not secret:
        # Prod ortamında env zorunlu olmalı; testlerde deterministik geçici anahtar
        secret = "dev-ephemeral-hmac-secret-set-env-in-prod"
    return secret


def hmac_sha256(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# 1. Oracle Bot Koruması (robots.txt — Tüm Tarayıcı/AI Botları Engelli)
# ---------------------------------------------------------------------------

BLOCKED_BOTS = [
    "*",
    "GPTBot",
    "ChatGPT-User",
    "ClaudeBot",
    "anthropic-ai",
    "PerplexityBot",
    "CCBot",
    "Google-Extended",
    "Googlebot",
    "Bingbot",
    "Bytespider",
]


def generate_robots_txt(output_dir: Path | None = None) -> str:
    """Oracle sunucu kaynaklarını korumak için tüm botları engelleyen robots.txt üretir."""
    if output_dir is None:
        output_dir = config.ROOT / "public"
    output_dir.mkdir(parents=True, exist_ok=True)

    lines = ["# Oracle Server Protection — Global Crawling Disabled"]
    for agent in BLOCKED_BOTS:
        lines.append(f"User-agent: {agent}")
        lines.append("Disallow: /")
        lines.append("")

    robots_path = output_dir / "robots.txt"
    robots_path.write_text("\n".join(lines), encoding="utf-8")
    return str(robots_path)


# ---------------------------------------------------------------------------
# 2. Devre Dışı Bırakılan Küresel Görünürlük Fonksiyonları (Geriye Dönük Uyum)
# ---------------------------------------------------------------------------

def generate_pSEO_pages(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"enabled": False, "pages_generated": 0, "reason": "global_visibility_disabled"}


def indexnow_ping(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"enabled": False, "pinged": 0, "successful": 0, "reason": "global_visibility_disabled"}


def generate_geo_pages(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"enabled": False, "pages_generated": 0, "reason": "global_visibility_disabled"}


def generate_llms_txt(*_args: Any, **_kwargs: Any) -> str:
    return ""


# ---------------------------------------------------------------------------
# 6. Gerçek modül köprüleri (E2E-12 diagnostic / proof card yolu)
# Eski stub'lar kaldırıldı: diagnostic kaydı stage_machine'ten, kanıt kartı
# proof_card modülünden gerçek veriyle üretilir; veri yoksa sahte kart yok.
# ---------------------------------------------------------------------------

def self_serve_diagnostic(tenant_id: str = "", *, domain: str = "") -> dict[str, Any]:
    """Tanışma/diagnostic sayfası kaydı — stage_machine'in gerçek kaydından.

    Kayıt yoksa 'disabled' değil açık neden döner; sayfa/URL uydurulmaz.
    """
    if not tenant_id:
        return {"enabled": False, "diagnostic": None, "reason": "tenant_id_required"}
    try:
        rec = stage_machine().get_state(tenant_id) or {}
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "diagnostic": None,
                "reason": f"stage_machine_error: {str(exc)[:80]}"}
    diag_url = str(rec.get("diagnostic_url") or "").strip()
    if not diag_url:
        return {"enabled": False, "diagnostic": None, "reason": "no_diagnostic_record"}
    return {
        "enabled": True,
        "diagnostic": {
            "tenant_id": tenant_id,
            "domain": domain or str(rec.get("domain") or ""),
            "diagnostic_url": diag_url,
            "evidence_id": str(rec.get("evidence_id") or ""),
            "sha256": str(rec.get("evidence_sha256") or ""),
        },
    }


def generate_proof_card(domain: str, diagnostics: dict[str, Any] | None = None,
                        *, turkish: bool = True) -> dict[str, Any]:
    """Kanıt kartı — nirvana.proof_card modülünden (ölçülen metrik zorunlu)."""
    if not domain:
        return {"enabled": False, "proof_card": None, "reason": "domain_required"}
    try:
        from nirvana import proof_card as _proof_card
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "proof_card": None,
                "reason": f"proof_card_unavailable: {str(exc)[:80]}"}
    url = _proof_card.proof_url(domain)
    if not diagnostics:
        return {"enabled": False, "proof_card": None, "url": url,
                "reason": "measurement_required"}
    card = _proof_card.build_vla_proof_card(domain, diagnostics, turkish=turkish)
    return {"enabled": True, "proof_card": card, "url": url}


# ---------------------------------------------------------------------------
# 3. Gerçek Kanıt Kapısı + Rolling Buffer + Priority Queue (Zero-Starvation)
# ---------------------------------------------------------------------------

def _is_business_hours(utc_offset: int, now_utc: datetime | None = None) -> bool:
    dt = now_utc or datetime.now(timezone.utc)
    local_hour = (dt.hour + utc_offset) % 24
    return 9 <= local_hour <= 17


def enqueue_verified_candidate(
    domain: str,
    sector: str,
    country: str,
    utc_offset: int,
    raw_bytes: bytes,
    diagnostics: dict[str, Any],
    revenue_eur: float,
    source_url: str | None = None,
) -> dict[str, Any]:
    """
    Yalnızca gerçek ölçülmüş metrikleri olan şirketleri kabul eder.
    Eksik/boş metrik varsa uydurma yapmaz, REJECTED_INSUFFICIENT_EVIDENCE döner.
    """
    required_keys = ("dom_ms", "slow_count", "bad_count")
    if not raw_bytes or not diagnostics or not all(k in diagnostics for k in required_keys):
        return {
            "ok": False,
            "status": "REJECTED_INSUFFICIENT_EVIDENCE",
            "domain": domain,
            "reason": "Doğrulanabilir ham metrik (dom_ms/slow_count/bad_count) eksik.",
        }
    if revenue_eur <= 0:
        return {
            "ok": False,
            "status": "REJECTED_INSUFFICIENT_EVIDENCE",
            "domain": domain,
            "reason": "Geçersiz gelir/ciro verisi.",
        }

    tenant_id = f"out_{hashlib.sha256(domain.lower().strip().encode()).hexdigest()[:12]}"
    url = source_url or f"https://{domain}/"

    ev = create_evidence(
        source_url=url,
        raw_bytes=raw_bytes,
        target_domain=domain,
        tenant_id=tenant_id,
        metrics={
            "origin": OUTBOUND_ORIGIN,
            "sector": sector,
            "country": country,
            **diagnostics,
        },
    )
    save_evidence(ev)

    shock = build_shock(
        diagnostics,
        revenue_eur=revenue_eur,
        currency="EUR",
        issue=f"verified margin leak ({sector})",
        report_id=f"OUT-{tenant_id}",
    )
    if not shock.get("ok"):
        return {
            "ok": False,
            "status": "REJECTED_INSUFFICIENT_EVIDENCE",
            "domain": domain,
            "reason": "Finansal kayıp deterministik olarak doğrulanamadı.",
        }

    daily_loss = float(shock.get("daily_loss", 0.0))
    window_loss = float(shock.get("window_loss", 0.0))
    if window_loss <= 5000.0:
        # 5.000 EUR bilet için ROI < 1x olan düşük niyetli hedefleri ele
        return {
            "ok": False,
            "status": "REJECTED_LOW_ROI",
            "domain": domain,
            "window_loss_eur": window_loss,
        }

    # Öncelik skoru: Pencere kaybı + yerel mesai saati bonusu
    bh_bonus = 1.25 if _is_business_hours(utc_offset) else 1.0
    priority_score = round(window_loss * bh_bonus, 2)

    cand = QualifiedCandidate(
        tenant_id=tenant_id,
        domain=domain,
        sector=sector,
        country=country,
        utc_offset=utc_offset,
        evidence_id=ev.evidence_id,
        sha256=ev.sha256,
        daily_loss_eur=round(daily_loss, 2),
        window_loss_eur=round(window_loss, 2),
        priority_score=priority_score,
        diagnostics=diagnostics,
        revenue_eur=revenue_eur,
    )

    state = _load_state()
    state["pool"][tenant_id] = asdict(cand)
    _save_state(state)

    return {
        "ok": True,
        "status": "QUEUED",
        "tenant_id": tenant_id,
        "priority_score": priority_score,
        "window_loss_eur": cand.window_loss_eur,
        "pool_size": len(state["pool"]),
        "target_buffer_size": DAILY_PRECISION_TARGET_LIMIT * ROLLING_BUFFER_MULTIPLIER,
    }


def dispatch_top_100_batch(
    limit: int = DAILY_PRECISION_TARGET_LIMIT,
    respect_quota_gate: bool = True,
) -> dict[str, Any]:
    """
    Havuzdaki en yüksek kayıp/ROI skorlu ilk `limit` (varsayılan 100) adayı
    Priority Queue ile seçer, HMAC token üretir ve gönderime hazırlar.
    Kota dolduğunda kalanları DEFERRED_QUOTA olarak ertesi güne bırakır.
    """
    effective_limit = min(limit, DAILY_PRECISION_TARGET_LIMIT)
    state = _load_state()
    pool: dict[str, dict[str, Any]] = state.get("pool", {})

    queued = [c for c in pool.values() if c.get("status") in ("QUEUED", "DEFERRED_QUOTA")]
    # Max-heap (negatif priority_score) ile en yüksek değerli adaylar en öne alınır
    heap = [(-float(c["priority_score"]), c["tenant_id"], c) for c in queued]
    heapq.heapify(heap)

    sm = stage_machine()
    secret = _hmac_secret()
    dispatched: list[dict[str, Any]] = []
    deferred = 0

    while heap:
        _, tid, cand = heapq.heappop(heap)
        if len(dispatched) >= effective_limit:
            cand["status"] = "DEFERRED_QUOTA"
            deferred += 1
            continue

        if respect_quota_gate and not can_afford(1):
            cand["status"] = "DEFERRED_QUOTA"
            deferred += 1
            continue

        if respect_quota_gate:
            increment(1)

        ts = int(time.time())
        nonce = str(uuid.uuid4())
        payload_str = f"{tid}:{cand['domain']}:{ts}:{nonce}"
        sig = hmac_sha256(secret, payload_str)
        token = f"{payload_str}:{sig}"
        exp = ts + 24 * 3600

        diag_url = f"/diagnostic?t={token}"
        demo_url = f"/demo?t={token}"
        webchat_url = f"/chat?sid={token}&t={tid}"

        cand["status"] = "DISPATCHED"
        cand["diagnostic_url"] = diag_url
        cand["demo_url"] = demo_url
        cand["webchat_token"] = token

        rec = sm._get(tid)
        rec.state = TenantState.ACTIVE
        rec.webchat_token = token
        rec.webchat_token_exp = float(exp)
        rec.diagnostic_url = diag_url

        state["dispatched"][tid] = cand
        dispatched.append(
            {
                "tenant_id": tid,
                "domain": cand["domain"],
                "priority_score": cand["priority_score"],
                "window_loss_eur": cand["window_loss_eur"],
                "diagnostic_url": diag_url,
                "demo_url": demo_url,
                "webchat_url": webchat_url,
            }
        )

    sm._save()
    _save_state(state)

    return {
        "ok": True,
        "dispatched_count": len(dispatched),
        "deferred_count": deferred,
        "daily_limit": DAILY_PRECISION_TARGET_LIMIT,
        "dispatched": dispatched,
    }


# ---------------------------------------------------------------------------
# 4. Tekrar Müşteri / Memnun Müşteri Köprüsü (Kotadan Bağımsız)
# ---------------------------------------------------------------------------

def repeat_customer_handoff(tenant_id: str, domain: str, request_note: str) -> dict[str, Any]:
    """
    Daha önce ödeme yapmış memnun müşteri Webchat linkine tekrar tıkladığında
    günlük 100 outbound kotasını tüketmeden yeni 5.000 EUR Payoneer + Webchat açar.
    """
    ts = int(time.time())
    nonce = str(uuid.uuid4())
    payload_str = f"{tenant_id}:{domain}:{ts}:{nonce}"
    token = f"{payload_str}:{hmac_sha256(_hmac_secret(), payload_str)}"

    from nirvana.payment import payment_link

    try:
        payoneer_url = payment_link()
    except Exception:
        payoneer_url = ""

    state = _load_state()
    state["repeat_orders"][f"{tenant_id}:{ts}"] = {
        "tenant_id": tenant_id,
        "domain": domain,
        "note": request_note,
        "origin": REPEAT_ORIGIN,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
    }
    _save_state(state)

    return {
        "ok": True,
        "tenant_id": tenant_id,
        "origin": REPEAT_ORIGIN,
        "consumed_outbound_quota": False,
        "webchat_url": f"/chat?sid={token}&t={tenant_id}",
        "payoneer_link": payoneer_url,
        "payoneer_amount": 5000.0,
        "payoneer_currency": "EUR",
        "nda_sla_invoice_escrow": True,
    }


# ---------------------------------------------------------------------------
# 5. Doğrulama Testi (Zero-Starvation + Priority 100 + Bot Engeli)
# ---------------------------------------------------------------------------

def self_test() -> int:
    # 1. robots.txt bot koruması
    robots_path = Path(generate_robots_txt())
    assert robots_path.exists()
    robots_text = robots_path.read_text(encoding="utf-8")
    assert "User-agent: *" in robots_text and "Disallow: /" in robots_text
    assert "GPTBot" in robots_text

    # 2. Küresel görünürlük kesin kapalı olmalı
    assert generate_pSEO_pages()["enabled"] is False
    assert indexnow_ping(["https://example.com"])["enabled"] is False
    assert generate_geo_pages()["enabled"] is False
    assert generate_llms_txt() == ""

    # 3. Eksik kanıt reddedilmeli (uydurma yok)
    rejected = enqueue_verified_candidate(
        domain="fake-no-metrics.com",
        sector="b2b",
        country="DE",
        utc_offset=1,
        raw_bytes=b"",
        diagnostics={},
        revenue_eur=50000.0,
    )
    assert rejected["ok"] is False
    assert rejected["status"] == "REJECTED_INSUFFICIENT_EVIDENCE"

    # 4. Priority Queue & Kesin 100 Kota Testi (120 gerçek aday -> top 100 seçilir)
    state = _load_state()
    state["pool"] = {}
    _save_state(state)

    for i in range(120):
        res = enqueue_verified_candidate(
            domain=f"firma-{i:03d}.de",
            sector="b2b-saas",
            country="DE",
            utc_offset=1,
            raw_bytes=f"real-dom-snapshot-{i}".encode(),
            diagnostics={"dom_ms": 3200 + i * 10, "slow_count": 3, "bad_count": 1},
            revenue_eur=25000.0 + i * 500.0,
        )
        assert res["ok"] is True, res

    batch = dispatch_top_100_batch(limit=100, respect_quota_gate=False)
    assert batch["dispatched_count"] == 100, batch
    assert batch["deferred_count"] == 20, batch
    # En yüksek skorlu aday en başta olmalı
    scores = [d["priority_score"] for d in batch["dispatched"]]
    assert scores == sorted(scores, reverse=True)

    print("PRECISION_OUTBOUND_100 SELF-TEST OK: Bot koruması + Priority 100 doğrulandı")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())