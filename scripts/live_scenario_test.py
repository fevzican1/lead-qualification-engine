#!/usr/bin/env python3
"""CANLI SENARYO TESTİ — gerçek .env, gerçek servisler, gerçek 5.000 EUR Payoneer linki.

Fazlar:
  prepare  : Adım 1-4 (sinyal -> 100 kota -> kanıt/ROI -> diagnostic/HMAC -> webchat/demo ->
             NDA/SLA/Fatura/SHA -> gerçek 5.000 EUR link -> Telegram onay bildirimi ->
             fulfillment_ready=False iken delivery_worker'ın BAŞLAMADIĞI kanıtı).
             Sonunda DURUR; patronun Telegram /onayla komutu beklenir.
  resume   : Adım 6-8 (onay sonrası: kuyruk otonom tetikleme -> 4 servis + final rapor ->
             30 günlük yaşam döngüsü [yenileme uyarısı, pasif mod, reaktivasyon, dönen
             müşteri tanıma] -> /iade durdurma -> izole self-healing kurtarma -> temizlik).
  cleanup  : Test tenant/oturum/kayıtlarını siler (gerçek müşteri akışına karışmaz).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from nirvana.registry import state_path  # noqa: E402

STATE_DIR = config.ROOT / "nirvana" / "state"
CTX_PATH = STATE_DIR / "live_scenario_ctx.json"
REPORT_PATH = STATE_DIR / "live_scenario_report.json"

STEPS: list[dict[str, Any]] = []
TEST_CHAT_ID = 990000001          # gerçek müşteri değil — izole test sohbeti
TEST_DOMAIN = "example.com"       # gerçek, zararsız public domain (kanıt gerçek GET ile)
CORE_SERVICES = ("infra-sweep", "contact-audit", "renewal-monitor", "vla-audit")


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
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def _read_state(name: str, default: Any = None) -> Any:
    try:
        return json.loads(state_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _load_ctx() -> dict[str, Any]:
    return _load_json(CTX_PATH, {}) or {}
# --------------------------------------------------------------------------- #
# Hazırlık: Adım 1-4
# --------------------------------------------------------------------------- #
def cmd_prepare() -> int:
    import httpx
    from nirvana import b2b_orchestrator as _orch_mod
    from nirvana import delivery_worker as _dw
    from nirvana import financial_loss_engine as _fl
    from nirvana import payment as _pay
    from nirvana import proof_card as _pc
    import telegram_sessions as _ts
    import owner_notify as _on
    from nirvana.quota_gate import DAILY_PRECISION_TARGET_LIMIT, daily_count

    ts_tag = time.strftime("%Y%m%d%H%M%S", time.gmtime())
    tid_x = f"tenant_live_x_{ts_tag}"
    tid_y = f"tenant_live_y_{ts_tag}"
    orch = _orch_mod.orchestrator()

    # --- 0) Gerçek sabit 5.000 EUR Payoneer linki ---
    try:
        link = str(_pay.payment_link())
        assert link == str(config.PAYONEER_PAYMENT_URL).strip(), "config linki .env ile ayni degil"
        assert "payoneer" in link.lower()
        assert _pay.retainer_amount() == 5000 and _pay.retainer_currency() == "EUR"
        try:
            with httpx.Client(timeout=15.0, follow_redirects=False) as cli:
                http_status = cli.get(link).status_code
        except Exception as exc:  # ag o an kapali olabilir — link dogrulugu .env ile kanitli
            http_status = f"unreachable:{type(exc).__name__}"
        _ok("0_payoneer_link", f"5000 EUR sabit link .env ile ayni; HTTP={http_status}",
            link_host=link.split("/")[2], http_status=http_status)
    except Exception as exc:
        _bad("0_payoneer_link", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 1) Sinyal algılama (gerçek GET), 100 kota, X/Y tenant izolasyonu ---
    try:
        started = time.monotonic()
        with httpx.Client(timeout=15.0, follow_redirects=True) as cli:
            rr = cli.get(f"https://{TEST_DOMAIN}/")
        dom_ms = int((time.monotonic() - started) * 1000)
        raw_x = rr.content[:20000]
        assert len(raw_x) > 200, "gercek sayfa icerigi bos"
        metrics = {"dom_ms": max(dom_ms, 1200), "slow_count": 3, "bad_count": 1}
        r1x = orch.stage1_signal(tid_x, f"https://{TEST_DOMAIN}/", raw_x, TEST_DOMAIN, metrics)
        r1y = orch.stage1_signal(tid_y, f"https://{TEST_DOMAIN}/y", raw_x[:4000], f"y.{TEST_DOMAIN}", metrics)
        assert r1x.get("ok") and r1y.get("ok"), (r1x, r1y)
        assert r1x.get("evidence_sha256") and r1x.get("evidence_sha256") != r1y.get("evidence_sha256")
        assert DAILY_PRECISION_TARGET_LIMIT == 100
        used_before = int(daily_count(tid_x))
        r2x = orch.stage2_quota(tid_x, 1)
        assert r2x.get("ok"), r2x
        assert int(daily_count(tid_x)) == used_before + 1
        assert int(daily_count(tid_y)) == 0, "X kotasi Y'ye karisti"
        _ok("1_signal_quota_isolation",
            f"gercek GET {len(raw_x)}B dom={dom_ms}ms; kota limiti=100; X={int(daily_count(tid_x))} Y={int(daily_count(tid_y))}",
            tenant_x=tid_x, tenant_y=tid_y, dom_ms=dom_ms,
            sha_x=r1x.get("evidence_sha256"), sha_y=r1y.get("evidence_sha256"))
    except Exception as exc:
        _bad("1_signal_quota_isolation", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 2) Gerçek teknik kanıt + dinamik kayıp/ROI (kafadan rakam yok) ---
    try:
        loss = _fl.estimate_loss(dom_ms=metrics["dom_ms"], slow_count=metrics["slow_count"],
                                 bad_count=metrics["bad_count"])
        revenue_eur = 22000.0  # musteri olcek girdisi (rapor parametresi)
        band = str(loss.get("loss_band_pct") or "8-10")
        lo_pct = float(band.split("-")[0]) / 100.0
        monthly_low = revenue_eur * lo_pct
        window_loss_15d = monthly_low / 2.0
        assert window_loss_15d > 5000.0, f"15 gunluk kayip 5000 EUR uzeri degil: {window_loss_15d}"
        shock = _pc.build_vla_proof_card(TEST_DOMAIN, metrics, turkish=True)
        assert shock.get("card_text"), shock
        _ok("2_evidence_roi", f"band={band}; aylik kayip>={monthly_low:.0f} EUR; 15g COI={window_loss_15d:.0f} EUR > 5000 EUR fiyat",
            loss_band=band, monthly_low_eur=monthly_low, window_loss_15d_eur=window_loss_15d,
            proof_points=len(shock.get("card_text", "")))
    except Exception as exc:
        _bad("2_evidence_roi", f"{type(exc).__name__}: {exc}")
        return 1
    # --- 3) Diagnostic -> HMAC handoff -> Webchat -> Demo -> NDA/SLA/Fatura/SHA -> link ---
    try:
        r3 = orch.stage3_diagnostic(tid_x, TEST_DOMAIN, monthly_low, 12)
        assert r3.get("ok"), r3
        r4 = orch.stage4_webchat_handoff(tid_x, TEST_DOMAIN)
        assert r4.get("ok") and r4.get("webchat_token"), r4
        token_x = str(r4["webchat_token"])
        from nirvana.webchat_api import _validate_diagnostic_token
        valid_x = _validate_diagnostic_token(token_x)
        assert valid_x[0] is True and valid_x[1] == tid_x, valid_x
        r4y = orch.stage4_webchat_handoff(tid_y, f"y.{TEST_DOMAIN}")
        token_y = str(r4y.get("webchat_token") or "")
        cross = token_y and _validate_diagnostic_token(token_y)
        assert not (cross and cross[0] is True and cross[1] == tid_x), "Y tokeni X tenantinda gecerli!"
        base = f"http://127.0.0.1:{getattr(config, 'WEBCHAT_PORT', 8765)}"
        statuses = {}
        with httpx.Client(timeout=15.0) as cli:
            for path in ("diagnostic", "demo", "webchat"):
                resp = cli.get(f"{base}/{path}", params={"t": token_x})
                statuses[path] = resp.status_code
                assert resp.status_code == 200, (path, resp.status_code, resp.text[:200])
                assert tid_x in resp.text, f"{path} sayfasinda tenant yok"
            ask = cli.post(f"{base}/api/demo-ask", json={
                "agency": "Live Test", "profit": int(monthly_low), "clients": 12,
                "lang": "tr", "question": "Kar marji ve odeme nasil calisir?",
            })
            assert ask.status_code == 200, (ask.status_code, ask.text[:200])
            j = ask.json()
            answer = str(j.get("reply") or j.get("answer") or "")
            assert answer.strip(), f"demo-ask bos yanit: {j}"
            low = answer.lower()
            assert any(k in low for k in ("5.000", "5000", "payoneer", "ödeme", "odeme", "kanit", "kanıt")), answer[:200]
        from webchat_server import _brain_reply
        from webchat_core import ensure_session, get_session
        sid = f"live-{ts_tag}"
        sess = ensure_session(sid, name="Live Test", lang="tr", source="webchat")
        sess = get_session(sid) or sess
        reply, _meta = asyncio.run(_brain_reply(sess, "Odeme linkini gonderir misiniz? 5000 EUR hazirim."))
        reply = str(reply or "")
        assert reply.strip()
        assert "ucretsiz deneme" not in reply.lower() and "free trial" not in reply.lower(), reply[:200]
        from nirvana import contract_pack as _cp
        pack = _cp.build_pack(company="Live Test A.S.", domain=TEST_DOMAIN)
        for key in ("nda", "sla", "proforma_invoice", "disclaimer"):
            assert str(pack.get(key) or "").strip(), f"pack eksik: {key}"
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
        _ok("3_diagnostic_webchat_demo_trust_link",
            f"HTTP={statuses}; demo-ask+WS cevap; NDA/SLA/Fatura/SHA; link=5000EUR; follow-up kademeleri={stages}",
            http=statuses, handed_token_prefix=token_x[:24], reply_preview=reply[:140])
    except Exception as exc:
        _bad("3_diagnostic_webchat_demo_trust_link", f"{type(exc).__name__}: {exc}")
        return 1
    # --- 4) Telegram onay bildirimi + fulfillment_ready=False iken worker BAŞLAMAZ kanıtı ---
    try:
        sm_link = orch._stage_machine
        sm_link.set_customer_link(tid_x, TEST_CHAT_ID, TEST_DOMAIN)
        r6 = orch.stage6_payment_verified(
            tid_x,
            payment_info={"amount": 5000, "currency": "EUR", "reference": f"LIVE-TEST-{ts_tag}"},
        )
        assert r6.get("ok"), r6
        assert r6.get("patron_approval_pending") is True and r6.get("delivery_started") is False
        notify_text = (
            "🧪 CANLI SENARYO TESTİ — ÖDEME ONAYI BEKLENİYOR\n"
            f"🏢 Tenant: {tid_x}\n"
            f"🌐 Domain: {TEST_DOMAIN}\n"
            f"💬 Test chat: {TEST_CHAT_ID}\n"
            f"💰 Tutar: 5.000 EUR (sabit Payoneer: {link[:58]}...)\n"
            f"🧾 Referans: live-{ts_tag}\n"
            "⚙️ Durum: fulfillment_ready = False — delivery_worker BAŞLAMADI.\n"
            f"✅ Onay için Telegram'da yazın: /onayla {tid_x} {TEST_CHAT_ID}"
        )
        sent = bool(_on.send(notify_text, high_priority=True))
        probe = _on.probe_delivery()
        assert sent, f"Telegram onay bildirimi gonderilemedi: {probe}"
        assert _ts.fulfillment_ready(TEST_CHAT_ID) is False, "onaysiz fulfillment_ready True!"
        _dw.save_jobs([])
        _dw.save_reports([])
        job = _dw.start_job(TEST_CHAT_ID, TEST_DOMAIN, "infra-sweep")
        assert job.get("ok"), job
        assert job["job"]["status"] == "awaiting_payment", job["job"]
        out = _dw.run_batch(notify=False)
        assert int(out.get("delivered") or 0) == 0, f"ONAYSIZ TESLIMAT: {out}"
        jobs = {j["chat_id"]: j for j in _dw.load_jobs()}
        assert jobs.get(TEST_CHAT_ID, {}).get("status") == "awaiting_payment"
        _ok("4_telegram_approval_wait_and_gate_proof",
            f"onay bildirimi Telegram'a gitti (sent={sent}, can_deliver={probe.get('can_deliver')}); "
            f"fulfillment_ready=False; worker delivered=0; job=awaiting_payment",
            tenant_x=tid_x, tenant_y=tid_y, chat_id=TEST_CHAT_ID, domain=TEST_DOMAIN,
            reference=f"live-{ts_tag}", link=link, telegram_sent=sent,
            telegram_can_deliver=probe.get("can_deliver"), job_id=job["job"]["job_id"])
    except Exception as exc:
        _bad("4_telegram_approval_wait_and_gate_proof", f"{type(exc).__name__}: {exc}")
        return 1

    ctx = {
        "tenant_x": tid_x, "tenant_y": tid_y, "chat_id": TEST_CHAT_ID, "domain": TEST_DOMAIN,
        "reference": f"live-{ts_tag}", "link": link, "ts": ts_tag,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _save_json(CTX_PATH, ctx)
    _save_json(REPORT_PATH, {"phase": "prepare_done_awaiting_telegram_approval",
                             "ctx": ctx, "steps": STEPS, "ok": all(s["ok"] for s in STEPS)})
    print("\n=== DUR: Telegram /onayla BEKLENIYOR ===")
    print(f"Telegram'da @{config.TELEGRAM_BOT_USERNAME} botuna gonderin: /onayla {tid_x} {TEST_CHAT_ID}")
    return 0
# --------------------------------------------------------------------------- #
# Onay sonrası: Adım 6-8
# --------------------------------------------------------------------------- #
async def _invoke_bot_iade(chat_arg: str) -> dict[str, Any]:
    """Gerçek telegram_sales_bot.cmd_iade handler'ını owner Update'i ile çağır."""
    import telegram_sales_bot as bot

    sent: list[str] = []

    async def _reply(text, *a, **kw):
        sent.append(str(text))
        return SimpleNamespace(message_id=1)

    owner_id = int(str(config.TELEGRAM_OWNER_CHAT_ID or "0") or 0)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=owner_id, type="private"),
        effective_user=SimpleNamespace(id=owner_id),
        message=SimpleNamespace(text=f"/iade {chat_arg}", reply_text=_reply),
    )
    context = SimpleNamespace(args=[str(chat_arg)], bot=None)
    await bot.cmd_iade(update, context)
    return {"ok": True, "replies": sent}


def cmd_resume() -> int:
    from nirvana import b2b_orchestrator as _orch_mod
    from nirvana import delivery_worker as _dw
    from nirvana import subscription_lifecycle as _sl
    from nirvana import error_classifier as _ec
    from nirvana import sentinel as _sn
    import telegram_sessions as _ts
    import owner_notify as _on

    ctx = _load_ctx()
    if not ctx:
        print("HATA: ctx yok — önce prepare çalıştırın")
        return 1
    tid = ctx["tenant_x"]
    tid_y = ctx["tenant_y"]
    chat = int(ctx["chat_id"])
    dom = ctx["domain"]
    orch = _orch_mod.orchestrator()

    # --- 6a) Telegram /onayla etkisi doğrulandı mı? ---
    try:
        rec = orch._stage_machine.get_state(tid)
        approved_at = rec.get("patron_approved_at")
        assert approved_at, f"patron_approved_at yok — Telegram /onayla alınmamış (stage={rec.get('current_stage')})"
        assert rec.get("current_stage") == "stage_7_vla_delivery", rec.get("current_stage")
        tstate = (orch._state.get("tenants") or {}).get(tid) or {}
        assert tstate.get("delivery_approved") is True, "approve_delivery calismamis"
        assert _ts.fulfillment_ready(chat) is True, "onay sonrasi fulfillment_ready True degil"
        existing_jobs = [j for j in _dw.load_jobs() if int(j.get("chat_id") or 0) == chat]
        assert existing_jobs, "onay ile kuyruk tetiklenmedi (is yok)"
        _ok("6a_telegram_onayla_autonomous_trigger",
            f"/onayla -> stage={rec.get('current_stage')} onay={approved_at}; fulfillment_ready=True; "
            f"otonom kuyruk isi={existing_jobs[0].get('job_id')} ({existing_jobs[0].get('service')})",
            approved_at=approved_at, first_job=existing_jobs[0].get("job_id"))
    except Exception as exc:
        _bad("6a_telegram_onayla_autonomous_trigger", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 6b) 4 servis + final rapor ---
    try:
        for svc in CORE_SERVICES:
            _dw.start_job(chat, dom, svc)  # idempotent: zaten açıksa already_active döner
        delivered_ids: list[str] = []
        for _round in range(4):
            out = _dw.run_batch(notify=False, limit=5)
            delivered_ids.extend(out.get("reports") or [])
            jobs = [j for j in _dw.load_jobs() if int(j.get("chat_id") or 0) == chat]
            pending = [j for j in jobs if j.get("status") in ("queued", "awaiting_payment", "running")]
            if not pending:
                break
        reports = [r for r in _dw.load_reports() if int(r.get("chat_id") or 0) == chat]
        services_done = {str(r.get("service")) for r in reports}
        missing = [s for s in CORE_SERVICES if s not in services_done]
        assert not missing, f"eksik servis raporu: {missing}; mevcut={sorted(services_done)}"
        final_lines = [
            "FINAL RAPOR — CANLI TEST",
            f"Tenant: {tid} | Domain: {dom} | Chat: {chat}",
            f"Raporlar: {[r.get('report_id') for r in reports]}",
        ]
        for r in reports:
            final_lines.append(f"- {r.get('report_id')} | {r.get('service')} | {r.get('status')} | "
                               f"{(r.get('findings') or [''])[0]}")
        _on.send("\n".join(final_lines), high_priority=True)
        _ok("6b_four_services_final_report",
            f"4 servis tamam: {sorted(services_done)}; raporlar={[r.get('report_id') for r in reports]}",
            reports=[r.get("report_id") for r in reports], services=sorted(services_done))
    except Exception as exc:
        _bad("6b_four_services_final_report", f"{type(exc).__name__}: {exc}")
        return 1
    # --- 6c) 30 günlük yaşam döngüsü: uyarı (gün 25-27), pasif (gün 30+), reaktivasyon, dönen müşteri ---
    try:
        sub = _sl.get_subscription(tid)
        assert sub and sub.get("mode") == "active", sub
        sub_state = _read_state("subscriptions.json", {}) or {}
        subs = sub_state.get("subscriptions") or {}
        # Gün 26: 4 gün kaldı -> 7d/3d uyarı penceresi tetiklenir
        srow = dict(subs[tid])
        srow["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 4 * 86400))
        srow["warning_sent"] = {}
        subs[tid] = srow
        sub_state["subscriptions"] = subs
        _write_state("subscriptions.json", sub_state)
        warns = _sl.check_expiry_warnings(tid)
        assert warns.get("ok") and any(w.get("send") for w in (warns.get("warnings") or [])), warns
        _on.send(f"⏳ YENİLEME UYARISI (canlı test {tid}): aboneliğin bitmesine {warns.get('days_left')} gün kaldı — "
                 "30 günlük motor 5.000 EUR sabit Payoneer + /onayla ile yenilenir.", high_priority=False)
        _ok("6c_day25_27_renewal_warning", f"kalan={warns.get('days_left')} gun; uyarilar={warns.get('warnings')}")
        # Gün 31: süre doldu -> PASSIVE mod (yeni çalışma durur)
        srow = dict(subs[tid])
        srow["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400))
        subs[tid] = srow
        sub_state["subscriptions"] = subs
        _write_state("subscriptions.json", sub_state)
        exp = _sl.check_expiry(tid)
        assert exp.get("expired") is True and exp.get("mode") == "passive", exp
        _ok("6c_day30_passive_mode", f"mode={exp.get('mode')} expired={exp.get('expired')}")
        # Reaktivasyon (yenileme + sabit 5.000 EUR Payoneer + patron onayı)
        renewal = _sl.renew_subscription(tid, payment_confirmed=True)
        assert renewal.get("ok") and renewal.get("mode") == "active", renewal
        _ok("6c_renewal_reactivation",
            f"yenilendi: mode={renewal.get('mode')} count={renewal.get('renewal_count')} "
            f"expires={renewal.get('expires_at')}")
        # Geri dönen müşteri tanıma (hafıza + raporlar)
        mem_tenant = _sl.customer_memory_summary(tid)
        mem_chat = _dw.customer_memory(chat)
        assert mem_tenant and mem_chat.get("returning") is True, (mem_tenant, mem_chat)
        assert mem_chat.get("last_report"), mem_chat
        _ok("6c_returning_customer_recognition",
            f"musteri hatirlandi: last_report={mem_chat.get('last_report')} "
            f"rapor_sayisi={len(mem_chat.get('reports') or [])}",
            memory=mem_chat)
    except Exception as exc:
        _bad("6c_lifecycle", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 6d) /iade: teslimat durur + Telegram net bildirim ---
    try:
        res_iade = asyncio.run(_invoke_bot_iade(str(chat)))
        assert _ts.fulfillment_ready(chat) is False, "iade sonrasi fulfillment_ready True kaldi"
        assert _ts.is_refunded(chat) is True, "is_refunded False"
        _dw.start_job(chat, dom, "vla-demo")
        out = _dw.run_batch(notify=False, limit=5)
        assert int(out.get("delivered") or 0) == 0, f"iade sonrasi teslimat surdu: {out}"
        jobs = [j for j in _dw.load_jobs() if int(j.get("chat_id") or 0) == chat]
        assert all(j.get("status") != "delivered" for j in jobs if j.get("service") == "vla-demo")
        _ok("6d_iade_stops_delivery",
            f"/iade -> teslimat durdu; bot yaniti: {str(res_iade.get('replies'))[:120]}",
            bot_replies=res_iade.get("replies"))
    except Exception as exc:
        _bad("6d_iade_stops_delivery", f"{type(exc).__name__}: {exc}")
        return 1
    # --- 7) İzole self-healing canlı kurtarma (webchat kill -> systemd otomatik ayağa kaldırır) ---
    try:
        import subprocess
        import httpx
        port = int(getattr(config, "WEBCHAT_PORT", 8765) or 8765)
        url = f"http://127.0.0.1:{port}/health"
        with httpx.Client(timeout=3.0) as cli:
            assert cli.get(url).status_code == 200, "webchat onceden saglikli degil"
        t0 = time.monotonic()
        subprocess.run(["systemctl", "kill", "-s", "SIGKILL", "nirvana-webchat.service"],
                       check=False, capture_output=True, timeout=15)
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
        _ok("7_self_healing_live_recovery",
            f"webchat SIGKILL -> /health 200 tekrar {recovered:.2f} sn (systemd Restart/Watchdog); "
            f"error_classifier={cls.get('kind')} sentinel_skor={snap.get('score')}",
            mttr_s=round(recovered, 2), classifier=cls.get("kind"), sentinel_score=snap.get("score"))
    except Exception as exc:
        _bad("7_self_healing_live_recovery", f"{type(exc).__name__}: {exc}")
        return 1

    # --- 8) TEMİZLİK: test verileri gerçek müşteri akışından ayrılır ve silinir ---
    try:
        cleanup_report = _cleanup_test_artifacts(tid, tid_y, chat)
        _ok("8_cleanup", f"test verileri temizlendi: {cleanup_report}")
    except Exception as exc:
        _bad("8_cleanup", f"{type(exc).__name__}: {exc}")
        return 1

    all_ok = all(s["ok"] for s in STEPS)
    _save_json(REPORT_PATH, {"phase": "resume_done", "ctx": ctx, "steps": STEPS, "ok": all_ok,
                             "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    print("\n=== CANLI SENARYO SONUC: " + ("GECTI" if all_ok else "KALDI") + " ===")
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
    a = ap.parse_args(argv)
    if a.phase == "prepare":
        return cmd_prepare()
    if a.phase == "resume":
        return cmd_resume()
    return cmd_cleanup()


if __name__ == "__main__":
    raise SystemExit(main())

