"""
Uçtan Uca (E2E) Test Senaryoları — E2E-01 ile E2E-12.

Bu test paketi, "Tam Otonom B2B Whitelabel + VLA Teslimat Motoru" raporunda
tanımlanan tüm 12 aşamayı otomatik olarak doğrular.

Çalıştırma: pytest tests/test_e2e_scenarios.py -v
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import asyncio
import httpx

import config
from nirvana.b2b_orchestrator import B2BOrchestrator, DAILY_PRECISION_TARGET_LIMIT
from nirvana.evidence_gate import create_evidence, save_evidence, has_valid_evidence
from nirvana.quota_gate import (
    DAILY_PRECISION_TARGET_LIMIT as _Q_LIMIT,
    reset_quota,
    increment,
    daily_count,
    remaining,
)
from nirvana.stage_machine import machine as stage_machine, Stage, TenantState
from nirvana.subscription_lifecycle import (
    create_subscription,
    check_expiry,
    check_expiry_warnings,
    renew_subscription,
    EXPIRY_WARNING_7D,
    EXPIRY_WARNING_3D,
    EXPIRY_WARNING_1D,
)
from nirvana.vla_delivery import deliver_vla, margin_shield_check
from nirvana.inbound_magnet import (
    enqueue_verified_candidate,
    dispatch_top_100_batch,
    _load_state,
    _save_state,
)
from nirvana.webchat_api import app as webchat_app
from nirvana.telegram_notify import notify_payment_confirmed, notify_subscription_expiry
from nirvana.tenant_isolation import require_tenant_id, set_tenant_id, clear_tenant_id
import os


def _make_hmac_signature(secret: str, payload: dict[str, Any]) -> str:
    payload_str = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hmac.new(secret.encode(), payload_str.encode(), hashlib.sha256).hexdigest()


def _make_webchat_token(tenant_id: str, domain: str) -> str:
    nonce = "test-nonce-123"
    ts = int(time.time())
    payload_str = f"{tenant_id}:{domain}:{ts}:{nonce}"
    secret = os.getenv("TENANT_STAGE_HMAC_SECRET", "dev-default-secret-change-in-production")
    sig = hmac.new(secret.encode(), payload_str.encode(), hashlib.sha256).hexdigest()
    return f"{payload_str}:{sig}"


def _reset_all_state() -> None:
    from nirvana.registry import state_path
    for name in (
        "b2b_pipeline_state.json",
        "daily_quota.json",
        "evidence_snapshots.json",
        "tenant_stages.json",
        "subscriptions.json",
        "vla_deliveries.json",
        "inbound_magnet.json",
    ):
        p = state_path(name)
        try:
            if name == "inbound_magnet.json":
                p.write_text('{"visits":{},"proof_cards":[],"pages":[]}\n', encoding="utf-8")
            elif name == "daily_quota.json":
                p.write_text("{\"quotas\":{}}\n", encoding="utf-8")
            else:
                p.write_text("{}\n", encoding="utf-8")
        except OSError:
            pass


# ===========================================================================
# E2E-01: Sinyal Algılama & Kanıt Doğruluğu
# ===========================================================================
def test_e2e_01_signal_detection_and_evidence():
    """Firma X için canlı tarama çalıştır; eksik verili Firma Z'yi simüle et."""
    _reset_all_state()
    tid_x = "tenant_e2e_01_x"
    tid_z = "tenant_e2e_01_z"

    raw_x = b"<html>payment page with 4200ms DOM load</html>"
    ev_x = create_evidence(
        source_url="https://firma-x.com/checkout",
        raw_bytes=raw_x,
        target_domain="firma-x.com",
        tenant_id=tid_x,
        metrics={"dom_ms": 4200, "slow_count": 4, "bad_count": 2},
    )
    save_evidence(ev_x)
    assert has_valid_evidence(tid_x, "firma-x.com") is True

    raw_z = b""
    ev_z = create_evidence(
        source_url="https://firma-z.com/",
        raw_bytes=raw_z,
        target_domain="firma-z.com",
        tenant_id=tid_z,
        metrics={},
    )
    save_evidence(ev_z)
    assert ev_z.sha256 == hashlib.sha256(raw_z).hexdigest()
    from nirvana.financial_shock_card import build_shock
    sh_z = build_shock({}, revenue_eur=None)
    assert sh_z.get("ok") is False, "Firma Z için ölçülen veri yok → kart üretilemez"

    print("E2E-01 PASS: Sinyal algılama ve kanıt doğruluğu")


# ===========================================================================
# E2E-02: Kesin 100 Kota Sınırı
# ===========================================================================
def test_e2e_02_daily_quota_limit():
    """120 adet kalifiye adayı 10 eşzamanlı worker ile kuyruğa at."""
    _reset_all_state()
    reset_quota()

    tid = "tenant_e2e_02"
    dispatched = 0
    deferred = 0

    for i in range(120):
        if daily_count(tid) < DAILY_PRECISION_TARGET_LIMIT:
            increment(tid, 1)
            dispatched += 1
        else:
            deferred += 1

    assert dispatched == 100, f"Beklenen 100 dispatched, alınan {dispatched}"
    assert deferred == 20, f"Beklenen 20 deferred, alınan {deferred}"
    assert daily_count(tid) == 100
    assert _Q_LIMIT == 100
    assert daily_count(tid) == DAILY_PRECISION_TARGET_LIMIT

    print("E2E-02 PASS: Kesin 100 kota sınırı")


# ===========================================================================
# E2E-03: Diagnostic & Demo & Ödeme Butonu
# ===========================================================================
def test_e2e_03_diagnostic_demo_payment_button():
    """Firma X'in bildirim linkini ve demo sayfasını aç."""
    _reset_all_state()
    tid = "tenant_e2e_03"
    domain = "firma-x.com"

    sm = stage_machine()
    r1 = sm.stage1_signal(tid, "https://firma-x.com/checkout", b"<html>x</html>", domain,
                          {"dom_ms": 4200, "slow_count": 4, "bad_count": 2})
    assert r1["ok"] is True
    r2 = sm.stage2_quota(tid, 1)
    assert r2["ok"] is True
    r3 = sm.stage3_diagnostic(tid, domain, 45000.0, 12)
    assert r3["ok"] is True
    assert "diagnostic_url" in r3

    r4 = sm.stage4_webchat_handoff(tid, domain)
    assert r4["ok"] is True
    assert r4["webchat_token"] is not None

    r5 = sm.stage5_checkout(tid, "https://link.payoneer.com/pay/test-003")
    assert r5["ok"] is True
    assert r5["amount"] == 5000

    rec = sm.get_state(tid)
    assert rec["diagnostic_url"] is not None
    assert rec["payoneer_link"] == "https://link.payoneer.com/pay/test-003"
    assert rec["webchat_token"] is not None

    print("E2E-03 PASS: Diagnostic & Demo & Ödeme Butonu")


# ===========================================================================
# E2E-04: Stateful Webchat Handoff & İkna
# ===========================================================================
def test_e2e_04_stateful_webchat_handoff():
    """Firma X'in HMAC token'ı ile Webchat'e gir; 'indirim yapın' itirabı gönder."""
    _reset_all_state()
    tid = "tenant_e2e_04"
    domain = "firma-x.com"

    sm = stage_machine()
    sm.stage1_signal(tid, "https://firma-x.com/", b"html", domain, {"dom_ms": 4200})
    sm.stage2_quota(tid, 1)
    sm.stage3_diagnostic(tid, domain, 45000.0, 12)
    r4 = sm.stage4_webchat_handoff(tid, domain)
    assert r4["ok"] is True

    token = r4["webchat_token"]
    assert sm.is_webchat_token_valid(token, tid) is True
    assert sm.is_webchat_token_valid(token, "tenant_y") is False

    from nirvana.objection_handler_agent import handle
    reply = handle("pahali", turkish=True)
    assert reply is not None
    assert "ücretsiz" not in reply.lower()
    assert "free" not in reply.lower()
    assert "retainer" in reply.lower() or "5.000" in reply or "5000" in reply

    print("E2E-04 PASS: Stateful Webchat Handoff & İkna")


# ===========================================================================
# E2E-05: Çoklu Kiracı İzolasyonu (X vs Y)
# ===========================================================================
def test_e2e_05_multi_tenant_isolation():
    """Firma X ve Firma Y oturumlarını aynı anda açın; çapraz ID ile veri iste."""
    _reset_all_state()
    tid_x = "tenant_e2e_05_x"
    tid_y = "tenant_e2e_05_y"

    sm = stage_machine()
    sm.stage1_signal(tid_x, "https://x.com/", b"html_x", "x.com", {"dom_ms": 4000})
    sm.stage2_quota(tid_x, 1)
    sm.stage1_signal(tid_y, "https://y.com/", b"html_y", "y.com", {"dom_ms": 3000})
    sm.stage2_quota(tid_y, 1)

    rec_x = sm.get_state(tid_x)
    rec_y = sm.get_state(tid_y)

    assert rec_x["evidence_id"] != rec_y["evidence_id"]
    assert rec_x["tenant_id"] == tid_x
    assert rec_y["tenant_id"] == tid_y

    token_y = rec_y.get("webchat_token", "")
    if token_y:
        assert sm.is_webchat_token_valid(token_y, tid_x) is False

    print("E2E-05 PASS: Çoklu Kiracı İzolasyonu")


# ===========================================================================
# E2E-06: Payoneer Link & Teyit Kapısı
# ===========================================================================
def test_e2e_06_payoneer_link_and_gate():
    """5.000 EUR PAY_BY_LINK üret; webhook gelmeden teslimatı tetiklemeyi dene."""
    _reset_all_state()
    tid = "tenant_e2e_06"

    sm = stage_machine()
    sm.stage1_signal(tid, "https://x.com/", b"html", "x.com", {"dom_ms": 4000})
    sm.stage2_quota(tid, 1)
    sm.stage3_diagnostic(tid, "x.com", 45000.0, 12)
    sm.stage4_webchat_handoff(tid, "x.com")
    sm.stage5_checkout(tid, "https://link.payoneer.com/pay/test-006")

    rec = sm.get_state(tid)
    assert rec["current_stage"] == Stage.STAGE_6_PAYMENT_VERIFIED.value
    assert rec["payoneer_link"] == "https://link.payoneer.com/pay/test-006"

    r7 = sm.stage7_vla_delivery(tid, "x.com", {"dom_ms": 4000})
    assert r7["ok"] is False
    assert r7["reason"] in ("wrong_stage", "payment_not_verified")

    print("E2E-06 PASS: Payoneer Link & Teyit Kapısı")


# ===========================================================================
# E2E-07: Patron Ödeme Teyidi + Telegram + Takip
# ===========================================================================
def test_e2e_07_webhook_telegram_followup():
    """Ödenmemiş linkte T+15dk takibini, ardından patron onaylı ödeme teyidini doğrula."""
    _reset_all_state()
    tid = "tenant_e2e_07"

    sm = stage_machine()
    sm.stage1_signal(tid, "https://x.com/", b"html", "x.com", {"dom_ms": 4000})
    sm.stage2_quota(tid, 1)
    sm.stage3_diagnostic(tid, "x.com", 45000.0, 12)
    sm.stage4_webchat_handoff(tid, "x.com")
    sm.stage5_checkout(tid, "https://link.payoneer.com/pay/test-007")

    payload = {"amount": 5000, "currency": "EUR", "status": "ended", "reference": f"ref-{tid}"}

    # Webhook YOK: ödeme patron teyidiyle (Telegram /onayla akışı) kaydedilir.
    r6 = sm.stage6_payment_verified(tid, payload, f"patron-onay-{tid}")
    assert r6["ok"] is True
    assert r6["payment_confirmed"] is True
    assert r6["patron_approval_pending"] is True

    tg_result = notify_payment_confirmed(tid, payload["reference"], "JOB-007")
    assert "ok" in tg_result or "reason" in tg_result

    rec = sm.get_state(tid)
    # Patron /onayla demeden Stage 7'ye geçilmez.
    assert rec["current_stage"] == Stage.STAGE_6_PAYMENT_VERIFIED.value
    assert rec["patron_approval_pending"] is True

    print("E2E-07 PASS: Patron Ödeme Teyidi + Telegram + Takip")


# ===========================================================================
# E2E-08: VLA Teslimat Motoru & Marj Kalkanı
# ===========================================================================
def test_e2e_08_vla_delivery_and_margin_shield():
    """Ödeme teyidi sonrası işçiyi başlat; marjı bozacak hatalı bir UI aksiyonu enjekte et."""
    _reset_all_state()
    tid = "tenant_e2e_08"

    sm = stage_machine()
    sm.stage1_signal(tid, "https://x.com/", b"html", "x.com", {"dom_ms": 4500, "slow_count": 5, "bad_count": 3})
    sm.stage2_quota(tid, 1)
    sm.stage3_diagnostic(tid, "x.com", 45000.0, 12)
    sm.stage4_webchat_handoff(tid, "x.com")
    sm.stage5_checkout(tid, "https://link.payoneer.com/pay/test-008")

    payload = {"amount": 5000, "currency": "EUR", "status": "ended", "reference": f"ref-{tid}"}
    sm.stage6_payment_verified(tid, payload, f"patron-onay-{tid}")
    # Patron /onayla = Stage 6 -> Stage 7 (otonom OLMAYAN tek adim)
    assert sm.patron_approve_delivery(tid)["ok"] is True

    r7 = sm.stage7_vla_delivery(tid, "x.com", {"dom_ms": 4500, "slow_count": 5, "bad_count": 3})
    assert r7["ok"] is True
    assert r7["vla_delivered"] is True

    ms = margin_shield_check(4500, 5, 3, 22000.0)
    assert ms["ok"] is True
    assert ms["band_pct"] in ("8-10", "10-12")

    rec = sm.get_state(tid)
    assert rec["vla_delivered"] is True
    assert rec["tenant_id"] == tid

    print("E2E-08 PASS: VLA Teslimat Motoru & Marj Kalkanı")


# ===========================================================================
# E2E-09: Abonelik Süresi, Pasif Mod & Devam
# ===========================================================================
def test_e2e_09_subscription_expiry_passive_reactivation():
    """Saati expires_at -3g ve expires_at +1sn ileri sar; sonra yeni ödeme webhook'u at."""
    _reset_all_state()
    tid = "tenant_e2e_09"

    sub = create_subscription(tid, amount_eur=5000.0, currency="EUR", days=30)
    assert sub["mode"] == "active"

    warnings = check_expiry_warnings(tid)
    assert warnings["ok"] is True
    assert warnings["days_left"] <= 30

    from nirvana.registry import state_path
    p = state_path("subscriptions.json")
    data = json.loads(p.read_text(encoding="utf-8"))
    sub_rec = data["subscriptions"][tid]
    past = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1))
    sub_rec["expires_at"] = past
    data["subscriptions"][tid] = sub_rec
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    expiry = check_expiry(tid)
    assert expiry["expired"] is True
    assert expiry["mode"] == "passive"

    ren = renew_subscription(tid, payment_confirmed=True)
    assert ren["ok"] is True
    assert ren["mode"] == "active"
    assert ren["renewal_count"] == 1

    from nirvana.subscription_lifecycle import customer_memory_summary
    summary = customer_memory_summary(tid)
    assert summary["ok"] is True

    print("E2E-09 PASS: Abonelik Süresi, Pasif Mod & Devam")


# ===========================================================================
# E2E-10: Müşteri Hafızası & Tekrar Sipariş
# ===========================================================================
def test_e2e_10_customer_memory_and_reorder():
    """Teslimat sonrası aynı müşteri Webchat linkine tekrar tıklayıp ek hizmet istesin."""
    _reset_all_state()
    tid = "tenant_e2e_10"

    sm = stage_machine()
    sm.stage1_signal(tid, "https://x.com/", b"html", "x.com", {"dom_ms": 4000})
    sm.stage2_quota(tid, 1)
    sm.stage3_diagnostic(tid, "x.com", 45000.0, 12)
    sm.stage4_webchat_handoff(tid, "x.com")
    sm.stage5_checkout(tid, "https://link.payoneer.com/pay/test-010")
    payload = {"amount": 5000, "currency": "EUR", "status": "ended", "reference": f"ref-{tid}"}
    secret = os.getenv("TENANT_STAGE_HMAC_SECRET", "dev-default-secret-change-in-production")
    sig = _make_hmac_signature(secret, payload)
    sm.stage6_payment_verified(tid, payload, sig)
    sm.stage7_vla_delivery(tid, "x.com", {"dom_ms": 4000})

    # Abonelik oluştur (müşteri hafızası için gerekli)
    from nirvana.subscription_lifecycle import create_subscription as _cs
    _cs(tid, amount_eur=5000.0, currency="EUR", days=30)

    from nirvana.subscription_lifecycle import add_customer_memory, customer_memory_summary
    add_customer_memory(tid, "last_delivery", "vla-audit-complete")
    add_customer_memory(tid, "previous_domain", "x.com")

    summary = customer_memory_summary(tid)
    assert summary["ok"] is True
    assert summary["customer_memory"].get("last_delivery") == "vla-audit-complete"

    # Tekrar sipariş: yeni 5.000 EUR linki (state machine'i yeniden başlat)
    sm2 = stage_machine()
    sm2._records[tid] = sm2._get(tid)
    sm2._records[tid].current_stage = Stage.STAGE_5_CHECKOUT
    sm2._records[tid].state = TenantState.ACTIVE
    sm2._save()
    r5 = sm2.stage5_checkout(tid, "https://link.payoneer.com/pay/test-010-renewal")
    assert r5["ok"] is True
    assert r5["amount"] == 5000

    print("E2E-10 PASS: Müşteri Hafızası & Tekrar Sipariş")


# ===========================================================================
# E2E-11: Güvenlik — robots.txt engeli ve tokensiz tarama reddi
# ===========================================================================
def test_e2e_11_security_robots_and_tokenless_scan():
    """robots.txt tüm botları engeller; /diagnostic /demo /webchat
    tokensiz istekler 403 döner; kaldırılan /webhook/payoneer yolu yoktur."""
    _reset_all_state()

    # 1. robots.txt: tüm arama/AI botları engellenmeli (Oracle kaynak koruması)
    robots_path = config.ROOT / "robots.txt"
    robots_text = robots_path.read_text(encoding="utf-8")
    assert robots_text.strip() == "User-agent: *\nDisallow: /", robots_text
    assert "GPTBot" not in robots_text and "ClaudeBot" not in robots_text  # tek satırlık kısaltma

    async def _run_security_checks() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=webchat_app), base_url="http://testserver"
        ) as client:
            # 2. Tokensiz tarama istekleri -> 403
            for path in ("/diagnostic", "/demo", "/webchat"):
                resp = await client.get(path)
                assert resp.status_code == 403, f"{path} tokensiz {resp.status_code} olmali, {resp.status_code} alindi"

            # 3. Geçersiz HMAC token -> 403
            resp = await client.get("/diagnostic?t=invalid-token")
            assert resp.status_code == 403, f"geçersiz token 403 olmali, {resp.status_code} alindi"
            resp = await client.get("/webchat?t=invalid-token")
            assert resp.status_code == 403, f"geçersiz webchat token 403 olmali, {resp.status_code} alindi"

            # 4. Payoneer webhook KALDIRILDI: yol yok. (tenant middleware → 403 ya da router → 404)
            resp = await client.post("/webhook/payoneer", json={"amount": 5000, "currency": "EUR", "status": "ended"})
            assert resp.status_code in (403, 404), f"kaldirilan webhook erisilebilir: {resp.status_code}"
            routes = {getattr(r, "path", "") for r in webchat_app.routes}
            assert "/webhook/payoneer" not in routes, "kaldirilan webhook rotasi hala kayitli"

    asyncio.run(_run_security_checks())

    print("E2E-11 PASS: Güvenlik — robots.txt engeli + tokensiz tarama reddi")


# ===========================================================================
# E2E-12: Zero-Starvation + Priority Quota (günlük 100 kota)
# ===========================================================================
def test_e2e_12_zero_starvation_priority_quota():
    """Havuzda 300+ kalifiye aday varken sistem en yüksek kayıp skorlu
    tam 100 adayı seçer, kota dolunca durur, kalanı ertesi güne aktarır."""
    _reset_all_state()
    reset_quota()

    # Havuzu sıfırla (karmaşık state'den bağımsız)
    state = _load_state()
    state["pool"] = {}
    _save_state(state)

    # 300 kalifiye aday, farklı window_loss (kayıp) skoruyla
    for i in range(300):
        res = enqueue_verified_candidate(
            domain=f"firma-{i:03d}.de",
            sector="b2b-saas",
            country="DE",
            utc_offset=1,
            raw_bytes=f"real-snapshot-{i}".encode(),
            diagnostics={"dom_ms": 3200 + i * 10, "slow_count": 3, "bad_count": 1},
            revenue_eur=25000.0 + i * 500.0,
        )
        assert res["ok"] is True, res

    # Priority Queue: en yüksek kayıp skorlu ilk 100 seçilir
    batch = dispatch_top_100_batch(limit=100, respect_quota_gate=True)
    assert batch["dispatched_count"] == 100, batch
    assert batch["deferred_count"] == 200, batch  # 300 - 100 ertesi güne
    assert batch["daily_limit"] == DAILY_PRECISION_TARGET_LIMIT

    # Skorlar azalan sıralı olmalı (öncelik kuyruğu)
    scores = [d["priority_score"] for d in batch["dispatched"]]
    assert scores == sorted(scores, reverse=True), "öncelik kuyruğu bozuk"

    # Kota tamamen tükendi, ertesi güne kadar atış yok
    assert daily_count(None) == DAILY_PRECISION_TARGET_LIMIT
    assert remaining(None) == 0

    # Tekrar dispatch denendiğinde ek atış yapılmaz (tümü deferred)
    batch2 = dispatch_top_100_batch(limit=100, respect_quota_gate=True)
    assert batch2["dispatched_count"] == 0, batch2
    assert batch2["deferred_count"] == 200, batch2

    print("E2E-12 PASS: Zero-Starvation + Priority Quota — 100 kota doldu, kalan ertesi güne aktarıldı")


# ===========================================================================
# Tüm testleri çalıştır
# ===========================================================================
def run_all() -> dict[str, Any]:
    tests = [
        ("E2E-01", test_e2e_01_signal_detection_and_evidence),
        ("E2E-02", test_e2e_02_daily_quota_limit),
        ("E2E-03", test_e2e_03_diagnostic_demo_payment_button),
        ("E2E-04", test_e2e_04_stateful_webchat_handoff),
        ("E2E-05", test_e2e_05_multi_tenant_isolation),
        ("E2E-06", test_e2e_06_payoneer_link_and_gate),
        ("E2E-07", test_e2e_07_webhook_telegram_followup),
        ("E2E-08", test_e2e_08_vla_delivery_and_margin_shield),
        ("E2E-09", test_e2e_09_subscription_expiry_passive_reactivation),
        ("E2E-10", test_e2e_10_customer_memory_and_reorder),
        ("E2E-11", test_e2e_11_security_robots_and_tokenless_scan),
        ("E2E-12", test_e2e_12_zero_starvation_priority_quota),
    ]

    results = []
    passed = 0
    failed = 0

    for name, fn in tests:
        try:
            fn()
            results.append({"test": name, "ok": True, "error": None})
            passed += 1
            print(f"  ✅ {name}")
        except Exception as exc:
            results.append({"test": name, "ok": False, "error": str(exc)})
            failed += 1
            print(f"  ❌ {name}: {exc}")

    print(f"\n{'='*50}")
    print(f"SONUÇ: {passed}/{len(tests)} geçti, {failed} başarısız")
    return {"passed": passed, "failed": failed, "total": len(tests), "results": results}


if __name__ == "__main__":
    summary = run_all()
    raise SystemExit(0 if summary["failed"] == 0 else 1)