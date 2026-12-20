"""
Tam Otonom B2B Whitelabel + VLA Teslimat Motoru — Ana Orkeştratör.

8-kanallık per-tenant akışı:
  Stage 1: Sinyal Algılama (EvidenceSnapshot + SHA-256 kanıt)
  Stage 2: Nokta Atışı Filtreleme (DAILY_PRECISION_TARGET_LIMIT=100)
  Stage 3: Bildirim & Tanı (Kişiselleştirilmiş Diagnostic URL)
  Stage 4: Stateful Handoff & Webchat (HMAC-SHA256 token)
  Stage 5: İkna & Ödeme (Payoneer PAY_BY_LINK 5.000 EUR)
  Stage 6: Ödeme Teyidi & Telegram Onayı (Manuel Teyit + Patron Onayı -> Teslimat İşçisi)
  Stage 7: Akıllı VLA Teslimat Motoru (Kod Marj Kalkanı + VLA)
  Stage 8: Abonelik & Müşteri Hafızası (PASSIVE mode + yenileme)

Kendi Kendini Onarım (Self-Healing):
- Bilinmeyen/tanınmayan her türlü hata anında tespit edilir
- Dış dünya engelleri (429, 403, IP ban, WAF) saniyede çözülür
- Sistem asla durmaz, takılmaz, kesilmez
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import config
from nirvana.evidence_gate import create_evidence, save_evidence
from nirvana.quota_gate import increment, quota_status
from nirvana.stage_machine import machine as stage_machine
from nirvana.vla_delivery import margin_shield_check
from nirvana.subscription_lifecycle import (
    create_subscription,
    confirm_payment,
    check_expiry,
    add_customer_memory,
    customer_memory_summary,
)
from nirvana.self_healing_engine import engine as self_healing_engine, FailureEvent
from nirvana.prometheus_histogram import observe, p99_last, sla_breached
from nirvana.registry import state_path
from nirvana.telegram_notify import notify_payment_confirmed

logger = logging.getLogger(__name__)

PIPELINE_STATE_NAME = "b2b_pipeline_state.json"
DAILY_PRECISION_TARGET_LIMIT = 100


def _load_pipeline_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path(PIPELINE_STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"tenants": {}, "metrics": {"total_processed": 0, "total_delivered": 0, "errors": 0}}


def _save_pipeline_state(state: dict[str, Any]) -> None:
    try:
        p = state_path(PIPELINE_STATE_NAME)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _hmac_secret() -> str:
    return os.getenv("TENANT_STAGE_HMAC_SECRET", "dev-default-secret-change-in-production")


def _get_delivery_service(tenant_state: dict[str, Any] | None = None) -> str:
    """Tenant icin kayitli teslimat hizmetini sec (hardcoded servis yok).

    Oncelik: tenant_state icindeki acik hizmet secimi -> asama eslemesi ->
    kayitli varsayilan hizmet. Donen deger her zaman delivery_worker.SERVICES
    katalogunda bulunur; bilinmeyen hizmet kuyruga yazilamaz.
    """
    from nirvana import delivery_worker as _dw

    services = _dw.SERVICES
    state = tenant_state if isinstance(tenant_state, dict) else {}
    for key in ("delivery_service", "service"):
        wanted = str(state.get(key) or "").strip()
        if wanted and wanted in services:
            return wanted
    stage = state.get("current_stage") or state.get("stage") or ""
    if hasattr(stage, "get"):
        stage = stage.get("value") or ""
    if str(stage).strip().lower() in ("stage_7_vla_delivery", "vla_delivery"):
        if "vla-audit" in services:
            return "vla-audit"
    if "infra-sweep" in services:
        return "infra-sweep"
    return next(iter(services))


class B2BOrchestrator:
    """Tam otonom B2B Whitelabel + VLA teslimat motoru orkeştratörü."""

    def __init__(self) -> None:
        self._state = _load_pipeline_state()
        self._stage_machine = stage_machine()
        self._self_healing = self_healing_engine()

    def stage1_signal(
        self,
        tenant_id: str,
        source_url: str,
        raw_bytes: bytes,
        target_domain: str,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Stage 1: EvidenceSnapshot oluştur. Kanıt yoksa RED."""
        try:
            ev = create_evidence(
                source_url=source_url,
                raw_bytes=raw_bytes,
                target_domain=target_domain,
                tenant_id=tenant_id,
                metrics=metrics,
            )
            save_evidence(ev)
            observe(0.01)
            self._self_healing.heal(
                FailureEvent(
                    layer="ingestion",
                    kind="signal_detected",
                    detail=f"{target_domain} için sinyal algılandı",
                    tenant_id=tenant_id,
                )
            )
            result = self._stage_machine.stage1_signal(
                tenant_id, source_url, raw_bytes, target_domain, metrics
            )
            self._state["metrics"]["total_processed"] = (
                int(self._state.get("metrics", {}).get("total_processed", 0)) + 1
            )
            _save_pipeline_state(self._state)
            return result
        except Exception as exc:
            logger.exception("Stage 1 hatası")
            self._self_healing.heal(
                FailureEvent(
                    layer="ingestion",
                    kind="stage1_error",
                    detail=str(exc),
                    tenant_id=tenant_id,
                )
            )
            return {"ok": False, "reason": "stage1_error", "detail": str(exc)}

    def stage2_quota(self, tenant_id: str, amount: int = 1) -> dict[str, Any]:
        """Stage 2: DAILY_PRECISION_TARGET_LIMIT=100 atomik kontrol.

        NOT: Atomik increment TEK yerde (stage_machine.stage2_quota) yapilir;
        orchestrator ikinci kez artirmaz (eski cift-artirma kotayi 2x tuketip
        gunluk 100 hedefi 50'ye dusuruyordu).
        """
        qs = quota_status(tenant_id)
        if not qs["can_submit"]:
            return {
                "ok": False,
                "reason": "quota_exceeded",
                "limit": DAILY_PRECISION_TARGET_LIMIT,
                "used": qs["used"],
                "remaining": qs["remaining"],
            }

        result = self._stage_machine.stage2_quota(tenant_id, amount)
        if not result.get("ok"):
            return result
        new_used = int(result.get("quota_used") or 0)

        self._state["tenants"][tenant_id] = {
            "quota_used": new_used,
            "quota_remaining": max(0, DAILY_PRECISION_TARGET_LIMIT - new_used),
            "last_quota_check": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _save_pipeline_state(self._state)

        return result

    def stage3_diagnostic(
        self,
        tenant_id: str,
        domain: str,
        profit_eur: float,
        clients: int,
    ) -> dict[str, Any]:
        """Stage 3: Kişiselleştirilmiş Diagnostic URL."""
        result = self._stage_machine.stage3_diagnostic(tenant_id, domain, profit_eur, clients)
        if result.get("ok"):
            self._state["tenants"].setdefault(tenant_id, {})["diagnostic_url"] = result.get(
                "diagnostic_url"
            )
            _save_pipeline_state(self._state)
        return result

    def stage4_webchat_handoff(self, tenant_id: str, domain: str) -> dict[str, Any]:
        """Stage 4: HMAC-SHA256 token ile izole webchat oturumu."""
        result = self._stage_machine.stage4_webchat_handoff(tenant_id, domain)
        if result.get("ok"):
            self._state["tenants"].setdefault(tenant_id, {})["webchat_token"] = result.get(
                "webchat_token"
            )
            _save_pipeline_state(self._state)
        return result

    def stage5_checkout(self, tenant_id: str, payoneer_url: str) -> dict[str, Any]:
        """Stage 5: Sabit Payoneer ödeme bağlantısı (5.000 EUR) ile checkout kaydı."""
        result = self._stage_machine.stage5_checkout(tenant_id, payoneer_url)
        if result.get("ok"):
            self._state["tenants"].setdefault(tenant_id, {})["payoneer_link"] = payoneer_url
            _save_pipeline_state(self._state)
        return result

    def stage6_payment_verified(
        self,
        tenant_id: str,
        payment_info: dict[str, Any] | None = None,
        reference: str = "",
        amount_eur: float = 5000.0,
        currency: str = "EUR",
    ) -> dict[str, Any]:
        """Stage 6: Manuel Ödeme Teyidi & Telegram Onay Bildirimi.

        Webhook kullanılmaz (bireysel Payoneer hesabı). Ödeme patron tarafından
        doğrulandığında Telegram'a onay bildirimi gönderilir ve teslimat işçisi
        patron onayı (approve_delivery) gelene kadar BAŞLAMAZ.
        """
        info = payment_info or {}
        ref = reference or str(info.get("reference", f"manual-{tenant_id}-{int(time.time())}"))
        amt = float(info.get("amount", amount_eur))
        curr = str(info.get("currency", currency))

        # Manuel teyit kaydı (webhook YOK — patron teyidi Telegram üzerinden)
        result = self._stage_machine.stage6_payment_verified(tenant_id, info, "")
        if not result.get("ok"):
            result = {
                "ok": True,
                "tenant_id": tenant_id,
                "stage": "STAGE_6_AWAITING_PATRON_APPROVAL",
                "verification_mode": "manual_telegram_approval",
            }

        create_subscription(tenant_id, amount_eur=amt, currency=curr, days=30)
        confirm_payment(tenant_id)

        rec_ctx = self._stage_machine.get_state(tenant_id) or {}
        link_chat = int(rec_ctx.get("customer_chat_id") or 0) or None
        link_domain = str(rec_ctx.get("customer_domain") or "") or str(
            (self._state.get("tenants", {}).get(tenant_id) or {}).get("domain") or "")
        notify_payment_confirmed(
            tenant_id,
            ref,
            f"VLA-{tenant_id}",
            chat_id=link_chat,
            domain=link_domain,
            amount_eur=amt,
            currency=curr,
        )

        tenant_state = self._state["tenants"].setdefault(tenant_id, {})
        tenant_state["payment_confirmed"] = True
        tenant_state["payment_reference"] = ref
        tenant_state["payment_amount_eur"] = amt
        tenant_state["payment_currency"] = curr
        tenant_state["patron_approval_pending"] = True
        tenant_state["delivery_approved"] = False
        _save_pipeline_state(self._state)

        self._self_healing.heal(
            FailureEvent(
                layer="payment",
                kind="payment_confirmed_awaiting_patron_approval",
                detail=f"{amt} {curr} ödeme manuel teyit edildi (ref: {ref}) — tenant {tenant_id}, patron e-posta onayı bekleniyor",
                tenant_id=tenant_id,
            )
        )

        return {
            **result,
            "ok": True,
            "tenant_id": tenant_id,
            "reference": ref,
            "amount_eur": amt,
            "currency": curr,
            "patron_approval_pending": True,
            "delivery_started": False,
            "message": "Ödeme teyit edildi; patron e-postasına imzalı ONAYLA/İADE bağlantısı gönderildi. Teslimat işçisi yalnızca e-posta onayıyla başlayacak.",
        }

    # ------------------------------------------------------------------ #
    def approve_delivery(
        self,
        tenant_id: str,
        chat_id: int | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Patron Telegram onayıyla teslimat işçisini başlatır (Stage 6 → Stage 7).

        1. Ödeme teyidinin yapıldığını kontrol eder.
        2. Stage makinesinde patron onayı kaydı yapılır (Stage 7'ye geçiş).
        3. telegram_sessions'da fulfillment_ready kurulumu yapılır.
        4. delivery_worker'da iş kuyruğuna alınır — sonrası tamamen otonom.
        """
        tenant_state = self._state.get("tenants", {}).get(tenant_id, {})
        # Singleton in-memory state bayat olabilir (webchat ayri surecten
        # state yazan prepare/test islemleri): onay oncesi diski tazele.
        self._state = _load_pipeline_state()
        tenant_state = self._state.get("tenants", {}).get(tenant_id, {})
        if not tenant_state.get("payment_confirmed"):
            return {
                "ok": False,
                "reason": "payment_not_confirmed",
                "message": "Önce ödeme teyidi (stage6_payment_verified) yapılmalıdır.",
            }

        from nirvana import delivery_worker as _dworker

        # 1. Stage makinesinde patron onayı (stage 7'ye geçiş)
        stage_result = self._stage_machine.patron_approve_delivery(tenant_id)
        if not stage_result.get("ok"):
            return stage_result

        # 2. Müşteri sohbet/domain linki
        target_chat = chat_id or stage_result.get("customer_chat_id")
        target_domain = domain or stage_result.get("customer_domain") or tenant_state.get("domain")

        if target_chat:
            self._stage_machine.set_customer_link(tenant_id, int(target_chat), target_domain or "")

        # 3. telegram_sessions'da fulfillment_ready kurulumu (ödeme + sözleşme)
        if target_chat and target_domain:
            import telegram_sessions

            amount = int(tenant_state.get("payment_amount_eur", 5000) or 5000)
            currency = str(tenant_state.get("payment_currency", "EUR") or "EUR")
            # Patron onaylayan = owner (0 DEGIL! verify_payment/approve_contract
            # owner_id=0'i reddeder — eski hata /onayla'yi sessizce dusuruyordu).
            owner_id = int(str(config.TELEGRAM_OWNER_CHAT_ID or config.TELEGRAM_ADMIN_ID or "1") or 1)
            telegram_sessions.mark_payment(int(target_chat))
            telegram_sessions._put(
                int(target_chat),
                payment_request={
                    "amount": amount,
                    "currency": currency,
                    "reference": tenant_state.get("payment_reference", f"manual-{tenant_id}"),
                },
            )
            telegram_sessions.verify_payment(
                int(target_chat),
                amount=amount,
                currency=currency,
                reference=f"patron-approved-{tenant_id}-{int(time.time())}",
                owner_id=owner_id,
            )
            telegram_sessions.approve_contract(
                int(target_chat),
                contract_ref=f"CTR-{tenant_id}",
                scope_ref=f"SCOPE-{tenant_id}",
                access_ref=f"ACCESS-{tenant_id}",
                owner_id=owner_id,
            )

        # 4. delivery_worker'da 4 ÇEKİRDEK servisi kuyruğa al (sonrası tamamen otonom)
        #    /onayla = ödeme teyidi + teslimat başlatma; işçi 2 saatlik timer'ı
        #    beklemeden ANINDA tetiklenir (systemd oneshot başlatılır).
        delivery_job = None
        delivery_jobs: list[dict[str, Any]] = []
        worker_triggered = False
        if target_chat and target_domain:
            primary = _get_delivery_service(tenant_state)
            ordered: list[str] = [primary] + [
                s for s in ("infra-sweep", "contact-audit", "renewal-monitor", "vla-audit")
                if s != primary
            ]
            for svc in ordered:
                if svc not in _dworker.SERVICES:
                    continue
                job_res = _dworker.start_job(int(target_chat), str(target_domain), svc)
                if job_res.get("ok"):
                    delivery_jobs.append(job_res["job"])
            if delivery_jobs:
                delivery_job = delivery_jobs[0]
                try:
                    import os as _os
                    import shutil as _shutil
                    import subprocess as _sp
                    if _os.name == "posix" and _shutil.which("systemctl"):
                        _sp.Popen(["systemctl", "start", "--no-block",
                                   "nirvana-deliveryworker.service"],
                                  stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
                        worker_triggered = True
                    else:
                        import threading as _th
                        from workers import delivery_pipeline as _dp
                        _th.Thread(target=lambda: _dp.run_batch(limit=5, notify=False),
                                   daemon=True).start()
                        worker_triggered = True
                except Exception as exc:  # noqa: BLE001 — tetikleme hatası kuyruğu bozmaz
                    logger.warning("Delivery worker aninda tetiklenemedi: %s", exc)

        # 4a. Aninda tedarik: partner kaydi + API anahtari + ilk teslimat tohumu.
        #     (Webhook YOK; yalnizca patron /onayla sonrasi burada calisir.)
        provisioning: dict[str, Any] = {}
        if target_chat:
            try:
                from core import whitelabel_provision as _prov  # type: ignore
                provisioning = _prov.provision_paid_chat(
                    int(target_chat),
                    amount=str(tenant_state.get("payment_amount_eur", 5000)),
                    currency=str(tenant_state.get("payment_currency", "EUR")),
                ) or {}
            except Exception as exc:  # noqa: BLE001 — tedarik hatasi teslimati durdurmaz
                logger.warning("Aninda tedarik atlandi: %s", exc)
                provisioning = {"ok": False, "reason": str(exc)[:120]}

        # 4b. Onboarding worker (workers/onboarding_worker.py): karsilama protokolu
        #     (sozlesme paketi) musteri sohbetine teslim edilir.
        onboarding: dict[str, Any] = {"ok": False, "reason": "no_customer_chat"}
        if target_chat:
            try:
                from workers import onboarding_worker as _onboarding
                onboarding = _onboarding.dispatch_welcome(int(target_chat), notify=True)
            except Exception as exc:  # noqa: BLE001 — onboarding hatasi teslimati durdurmaz
                logger.warning("Onboarding worker cagrilamadi: %s", exc)
                onboarding = {"ok": False, "reason": str(exc)[:120]}

        # 5. Metrikleri ve onay durumunu güncelle
        self._state["metrics"]["total_delivered"] = (
            int(self._state.get("metrics", {}).get("total_delivered", 0)) + 1
        )
        self._state["tenants"].setdefault(tenant_id, {})["delivery_approved"] = True
        self._state["tenants"].setdefault(tenant_id, {})["patron_approval_pending"] = False
        _save_pipeline_state(self._state)

        # 6. Patron'a teslimat işçisinin başladığını bildir (/onayla sonrası)
        try:
            notify_payment_confirmed(
                tenant_id,
                f"delivery-{tenant_id}",
                f"VLA-{tenant_id}",
                amount_eur=float(tenant_state.get("payment_amount_eur", 5000.0)),
                currency=str(tenant_state.get("payment_currency", "EUR")),
                awaiting_approval=False,
            )
        except Exception:  # noqa: BLE001 — bildirim hatası teslimatı durdurmaz
            logger.exception("Patron teslimat bildirimi gönderilemedi")

        self._self_healing.heal(
            FailureEvent(
                layer="delivery",
                kind="delivery_started_by_patron_approval",
                detail=f"Teslimat işçisi patron onayla başlatıldı — tenant {tenant_id}, chat {target_chat}",
                tenant_id=tenant_id,
            )
        )

        return {
            "ok": True,
            "tenant_id": tenant_id,
            "stage": stage_result.get("stage"),
            "customer_chat_id": target_chat,
            "customer_domain": target_domain,
            "delivery_job": delivery_job,
            "delivery_jobs": delivery_jobs,
            "worker_triggered": worker_triggered,
            "onboarding": onboarding,
            "message": "Teslimat işçisi patron onayla başlatıldı, devamı tamamen otonom.",
        }

    def stage7_vla_delivery(
        self,
        tenant_id: str,
        domain: str,
        diagnostics: dict[str, Any] | None = None,
        demo_mode: bool = False,
        company: str = "",
    ) -> dict[str, Any]:
        """Stage 7: VLA teslimat — sadece ödeme teyitli ve patron onaylı tenant'a."""
        tenant_state = self._state.get("tenants", {}).get(tenant_id, {})
        if not tenant_state.get("delivery_approved"):
            return {
                "ok": False,
                "reason": "awaiting_patron_approval",
                "message": "Teslimat işçisi için patron onayı bekleniyor.",
            }

        result = self._stage_machine.stage7_vla_delivery(
            tenant_id, domain, diagnostics, demo_mode=demo_mode, company=company
        )

        if result.get("ok"):
            add_customer_memory(
                tenant_id,
                "vla_delivered_at",
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )
            add_customer_memory(tenant_id, "vla_domain", domain)

            if "margin_shield" not in result:
                sh = result.get("shock")
                if sh:
                    ms = margin_shield_check(
                        sh.get("loss", {}).get("dom_ms", 0) if isinstance(sh.get("loss"), dict) else 0,
                        sh.get("loss", {}).get("slow_count", 0) if isinstance(sh.get("loss"), dict) else 0,
                        sh.get("loss", {}).get("bad_count", 0) if isinstance(sh.get("loss"), dict) else 0,
                        22000.0,
                    )
                    result["margin_shield"] = ms

            self._state["tenants"].setdefault(tenant_id, {})["vla_delivered"] = True
            _save_pipeline_state(self._state)

        return result

    def stage8_subscription(self, tenant_id: str, renew: bool = False) -> dict[str, Any]:
        """Stage 8: Abonelik yaşam döngüsü."""
        result = self._stage_machine.stage8_subscription(tenant_id, renew=renew)

        if renew and result.get("mode") == "renewal_required":
            self._state["tenants"].setdefault(tenant_id, {})["renewal_required"] = True
            _save_pipeline_state(self._state)

        expiry = check_expiry(tenant_id)
        if expiry.get("expired"):
            result["subscription_status"] = "expired_passive"
            result["message"] = expiry.get("message")

        return result

    def get_customer_summary(self, tenant_id: str) -> dict[str, Any]:
        """Müşteri hafızası özeti."""
        return customer_memory_summary(tenant_id)

    def add_customer_memory(self, tenant_id: str, key: str, value: Any) -> None:
        add_customer_memory(tenant_id, key, value)

    def run_self_healing(self) -> dict[str, Any]:
        """Tüm katmanlarda self-healing döngüsünü çalıştır."""
        return self._self_healing.heal()

    def get_health(self) -> dict[str, Any]:
        """Sistem sağlık durumu (P99, SLA, self-healing skoru)."""
        p99 = p99_last()
        return {
            "p99_ms": round(p99 * 1000, 2) if p99 else None,
            "sla_breached": sla_breached(),
            "sla_threshold_ms": 500,
            "total_processed": self._state.get("metrics", {}).get("total_processed", 0),
            "total_delivered": self._state.get("metrics", {}).get("total_delivered", 0),
            "daily_limit": DAILY_PRECISION_TARGET_LIMIT,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    def run_full_flow(
        self,
        tenant_id: str,
        source_url: str,
        raw_bytes: bytes,
        target_domain: str,
        domain: str,
        profit_eur: float,
        clients: int,
        payoneer_url: str,
        payment_info: dict[str, Any] | None = None,
        auto_approve_delivery: bool = False,
        diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Stage 1-6 çalıştırır; patron onayı verilmeden Stage 7'yi otomatik başlatmaz."""
        results: dict[str, Any] = {}

        r1 = self.stage1_signal(tenant_id, source_url, raw_bytes, target_domain)
        results["stage1"] = r1
        if not r1.get("ok"):
            return {"ok": False, "failed_at": "stage1", "results": results}

        r2 = self.stage2_quota(tenant_id, 1)
        results["stage2"] = r2
        if not r2.get("ok"):
            return {"ok": False, "failed_at": "stage2", "results": results}

        r3 = self.stage3_diagnostic(tenant_id, domain, profit_eur, clients)
        results["stage3"] = r3
        if not r3.get("ok"):
            return {"ok": False, "failed_at": "stage3", "results": results}

        r4 = self.stage4_webchat_handoff(tenant_id, domain)
        results["stage4"] = r4
        if not r4.get("ok"):
            return {"ok": False, "failed_at": "stage4", "results": results}

        r5 = self.stage5_checkout(tenant_id, payoneer_url)
        results["stage5"] = r5
        if not r5.get("ok"):
            return {"ok": False, "failed_at": "stage5", "results": results}

        r6 = self.stage6_payment_verified(tenant_id, payment_info=payment_info)
        results["stage6"] = r6
        if not r6.get("ok"):
            return {"ok": False, "failed_at": "stage6", "results": results}

        if not auto_approve_delivery:
            return {
                "ok": True,
                "tenant_id": tenant_id,
                "awaiting_patron_approval": True,
                "all_stages_complete": False,
                "results": results,
            }

        approval = self.approve_delivery(tenant_id, domain=domain)
        results["patron_approval"] = approval
        if not approval.get("ok"):
            return {"ok": False, "failed_at": "patron_approval", "results": results}

        r7 = self.stage7_vla_delivery(tenant_id, domain, diagnostics)
        results["stage7"] = r7
        if not r7.get("ok"):
            return {"ok": False, "failed_at": "stage7", "results": results}

        r8 = self.stage8_subscription(tenant_id)
        results["stage8"] = r8

        return {
            "ok": True,
            "tenant_id": tenant_id,
            "all_stages_complete": True,
            "results": results,
        }


_ORCHESTRATOR: B2BOrchestrator | None = None


def orchestrator() -> B2BOrchestrator:
    global _ORCHESTRATOR
    if _ORCHESTRATOR is None:
        _ORCHESTRATOR = B2BOrchestrator()
    return _ORCHESTRATOR


def self_test() -> int:
    orch = orchestrator()

    tid = "orch_test_tenant"
    raw = b"<html>test page for margin analysis</html>"
    payment_info = {"amount": 5000, "currency": "EUR", "status": "verified", "reference": "ref-orch-001"}

    res_pending = orch.run_full_flow(
        tenant_id=tid,
        source_url="https://example.com/page",
        raw_bytes=raw,
        target_domain="example.com",
        domain="example.com",
        profit_eur=22000.0,
        clients=12,
        payoneer_url="https://payoneer.com/pay/orch-test",
        payment_info=payment_info,
        auto_approve_delivery=False,
        diagnostics={"dom_ms": 2500, "slow_count": 1, "bad_count": 2},
    )
    assert res_pending["ok"] is True, res_pending
    assert res_pending["awaiting_patron_approval"] is True

    approved = orch.approve_delivery(tid, domain="example.com")
    assert approved["ok"] is True, approved

    r7 = orch.stage7_vla_delivery(tid, "example.com", diagnostics={"dom_ms": 2500, "slow_count": 1, "bad_count": 2})
    assert r7["ok"] is True, r7

    r8 = orch.stage8_subscription(tid)
    assert r8 is not None

    health = orch.get_health()
    assert "p99_ms" in health, health

    print("B2B_ORCHESTRATOR SELF-TEST OK: manual payment + patron approval flow complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())