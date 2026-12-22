"""
8-Stage State Machine per Tenant (Multi-Tenant İzolasyonlu).

Her tenant_id için bağımsız yaşam döngüsü durum makinesi:
  Stage 1: Sinyal Algılama (Ingestion) — EvidenceSnapshot + SHA-256
  Stage 2: Nokta Atışı Filtreleme (Quota) — DAILY_PRECISION_TARGET_LIMIT=100
  Stage 3: Bildirim & Tanı (Dispatch) — Kişiselleştirilmiş Diagnostic URL
  Stage 4: Stateful Handoff & Webchat — HMAC-SHA256 token
  Stage 5: İkna & Ödeme (Checkout) — Payoneer PAY_BY_LINK 5.000 EUR
  Stage 6: Ödeme Teyidi & Alarm — Patron teyidi (/verifypayment → /onayla)
  Stage 7: Akıllı VLA Teslimat Motoru — VLA + Margin Shield
  Stage 8: Abonelik & Müşteri Hafızası — PASSIVE mode + yenileme

Kural: Bir sonraki aşama, bir önceki aşamanın kriptografik veya veritabanı
düzeyindeki doğrulaması olmadan tetiklenemez.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from nirvana.evidence_gate import create_evidence, save_evidence
from nirvana.quota_gate import can_afford, increment, quota_status
from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "tenant_stages.json"

# Payoneer sabit tutar (5.000 EUR) — indirim yok
PAYONEER_PAY_BY_LINK_AMOUNT = 5000
PAYONEER_PAY_BY_LINK_CURRENCY = "EUR"

# HMAC secret (deploy ile .env'den alınmalı)
HMAC_SECRET_ENV = "TENANT_STAGE_HMAC_SECRET"


class Stage(str, Enum):
    STAGE_1_SIGNAL = "stage_1_signal"
    STAGE_2_QUOTA = "stage_2_quota"
    STAGE_3_DIAGNOSTIC = "stage_3_diagnostic"
    STAGE_4_WEBCHAT_HANDOFF = "stage_4_webchat_handoff"
    STAGE_5_CHECKOUT = "stage_5_checkout"
    STAGE_6_PAYMENT_VERIFIED = "stage_6_payment_verified"
    STAGE_7_VLA_DELIVERY = "stage_7_vla_delivery"
    STAGE_8_SUBSCRIPTION = "stage_8_subscription"


class TenantState(str, Enum):
    IDLE = "idle"
    ACTIVE = "active"
    PASSIVE = "passive"
    REJECTED = "rejected"
    COMPLETED = "completed"


@dataclass
class TenantStageRecord:
    tenant_id: str
    current_stage: Stage = Stage.STAGE_1_SIGNAL
    state: TenantState = TenantState.IDLE
    stages_completed: list[str] = field(default_factory=list)
    evidence_id: str | None = None
    evidence_sha256: str | None = None
    quota_used_today: int = 0
    diagnostic_url: str | None = None
    webchat_token: str | None = None
    webchat_token_exp: float | None = None
    payoneer_link: str | None = None
    # Otonom OLMAYAN tek adım: ödeme teyidi patronun Telegram /onayla komutuyla düşer.
    payment_verified: bool = False
    payment_confirmed_at: str | None = None
    # Ödeme teyidi sonrası patron onayı beklemede mi? (Stage 6 → Stage 7 köprüsü)
    patron_approval_pending: bool = False
    patron_approved_at: str | None = None
    # Müşteri Telegram sohbeti (teslimat işçisi için fulfillment_ready kurulumu)
    customer_chat_id: int | None = None
    customer_domain: str | None = None
    vla_delivered: bool = False
    vla_report_id: str | None = None
    subscription_expires_at: str | None = None
    subscription_mode: str = "inactive"
    customer_memory: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    updated_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["current_stage"] = self.current_stage.value
        d["state"] = self.state.value
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TenantStageRecord":
        data = dict(data)
        if "current_stage" in data and isinstance(data["current_stage"], str):
            data["current_stage"] = Stage(data["current_stage"])
        if "state" in data and isinstance(data["state"], str):
            data["state"] = TenantState(data["state"])
        return cls(**data)


def threading_lock():
    import threading

    return threading.Lock()


def os_hmac_secret() -> str:
    import os

    return os.getenv(HMAC_SECRET_ENV, "dev-default-secret-change-in-production")


class TenantStageMachine:
    """8-stage state machine per tenant with strict isolation."""

    def __init__(self) -> None:
        self._records: dict[str, TenantStageRecord] = {}
        self._lock = threading_lock()
        self._load()

    # ------------------------------------------------------------------ #
    # persistence
    # ------------------------------------------------------------------ #
    def _load(self) -> None:
        try:
            raw = state_path(STATE_NAME).read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                for tid, rec in data.items():
                    self._records[tid] = TenantStageRecord.from_dict(rec)
        except (OSError, ValueError):
            self._records = {}

    def _save(self) -> None:
        try:
            p = state_path(STATE_NAME)
            tmp = p.with_suffix(".tmp")
            data = {tid: rec.to_dict() for tid, rec in self._records.items()}
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(p)
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _get(self, tenant_id: str) -> TenantStageRecord:
        # Diski her erisimde tazele: webchat servisi ve test/prepare ayri surecler
        # oldugu icin in-memory state bayat olabiliyordu (ornegin stage6
        # payment_verified sonrasi patron onayi "no_pending_approval" donuyordu).
        self._load()
        if tenant_id not in self._records:
            self._records[tenant_id] = TenantStageRecord(tenant_id=tenant_id)
            self._save()
        return self._records[tenant_id]

    def _touch(self, rec: TenantStageRecord) -> None:
        rec.updated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # ------------------------------------------------------------------ #
    # Stage 1: Sinyal Algılama (Ingestion)
    # ------------------------------------------------------------------ #
    def stage1_signal(
        self,
        tenant_id: str,
        source_url: str,
        raw_bytes: bytes,
        target_domain: str,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Stage 1: EvidenceSnapshot oluştur. Kanıt yoksa RED."""
        rec = self._get(tenant_id)
        if rec.state == TenantState.REJECTED:
            return {"ok": False, "reason": "tenant_rejected", "stage": rec.current_stage.value}

        ev = create_evidence(
            source_url=source_url,
            raw_bytes=raw_bytes,
            target_domain=target_domain,
            tenant_id=tenant_id,
            metrics=metrics,
        )
        save_evidence(ev)

        rec.evidence_id = ev.evidence_id
        rec.evidence_sha256 = ev.sha256
        rec.current_stage = Stage.STAGE_2_QUOTA
        rec.state = TenantState.ACTIVE
        self._touch(rec)
        self._save()

        return {
            "ok": True,
            "stage": rec.current_stage.value,
            "evidence_id": ev.evidence_id,
            "sha256": ev.sha256,
            "tenant_id": tenant_id,
        }

    # ------------------------------------------------------------------ #
    # Stage 2: Nokta Atışı Filtreleme (Quota)
    # ------------------------------------------------------------------ #
    def stage2_quota(self, tenant_id: str, amount: int = 1) -> dict[str, Any]:
        """Stage 2: DAILY_PRECISION_TARGET_LIMIT=100 atomik kontrol."""
        rec = self._get(tenant_id)
        if rec.state != TenantState.ACTIVE or rec.current_stage != Stage.STAGE_2_QUOTA:
            return {"ok": False, "reason": "wrong_stage", "stage": rec.current_stage.value}

        if not can_afford(tenant_id, amount):
            rec.state = TenantState.REJECTED
            self._touch(rec)
            self._save()
            return {
                "ok": False,
                "reason": "quota_exceeded",
                "stage": rec.current_stage.value,
                "limit": 100,
                "used": rec.quota_used_today,
            }

        new_used = increment(tenant_id, amount)
        rec.quota_used_today = new_used
        rec.current_stage = Stage.STAGE_3_DIAGNOSTIC
        self._touch(rec)
        self._save()

        return {
            "ok": True,
            "stage": rec.current_stage.value,
            "quota_used": new_used,
            "remaining": 100 - new_used,
            "tenant_id": tenant_id,
        }

    # ------------------------------------------------------------------ #
    # Stage 3: Bildirim & Tanı (Dispatch)
    # ------------------------------------------------------------------ #
    def stage3_diagnostic(
        self,
        tenant_id: str,
        domain: str,
        profit_eur: float,
        clients: int,
    ) -> dict[str, Any]:
        """Stage 3: Kişiselleştirilmiş Diagnostic URL oluştur."""
        rec = self._get(tenant_id)
        if rec.state != TenantState.ACTIVE or rec.current_stage != Stage.STAGE_3_DIAGNOSTIC:
            return {"ok": False, "reason": "wrong_stage", "stage": rec.current_stage.value}

        seed = f"{tenant_id}:{domain}:{profit_eur}:{clients}".encode()
        diag_hash = hashlib.sha256(seed).hexdigest()[:16]
        diagnostic_url = f"/chat?sid=diag-{diag_hash}&t={tenant_id}&d={domain}&p={int(profit_eur)}&c={clients}"

        rec.diagnostic_url = diagnostic_url
        rec.current_stage = Stage.STAGE_4_WEBCHAT_HANDOFF
        self._touch(rec)
        self._save()

        return {
            "ok": True,
            "stage": rec.current_stage.value,
            "diagnostic_url": diagnostic_url,
            "diagnostic_hash": diag_hash,
            "profit_eur": profit_eur,
            "clients": clients,
            "tenant_id": tenant_id,
        }

    # ------------------------------------------------------------------ #
    # Stage 4: Stateful Handoff & Webchat (HMAC-SHA256 token)
    # ------------------------------------------------------------------ #
    def stage4_webchat_handoff(
        self,
        tenant_id: str,
        domain: str,
        session_ttl_hours: int = 24,
    ) -> dict[str, Any]:
        """Stage 4: HMAC-SHA256 token ile izole webchat oturumu."""
        rec = self._get(tenant_id)
        if rec.state != TenantState.ACTIVE or rec.current_stage != Stage.STAGE_4_WEBCHAT_HANDOFF:
            return {"ok": False, "reason": "wrong_stage", "stage": rec.current_stage.value}

        nonce = secrets.token_hex(16)
        ts = int(time.time())
        payload = f"{tenant_id}:{domain}:{ts}:{nonce}"
        secret = os_hmac_secret()
        sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        token = f"{payload}:{sig}"

        exp = ts + session_ttl_hours * 3600
        rec.webchat_token = token
        rec.webchat_token_exp = float(exp)
        rec.current_stage = Stage.STAGE_5_CHECKOUT
        self._touch(rec)
        self._save()

        return {
            "ok": True,
            "stage": rec.current_stage.value,
            "webchat_token": token,
            "token_exp": exp,
            "webchat_url": f"/chat?sid={token}&t={tenant_id}",
            "tenant_id": tenant_id,
        }

    # ------------------------------------------------------------------ #
    # Stage 5: İkna & Ödeme (Checkout) — Payoneer PAY_BY_LINK 5.000 EUR
    # ------------------------------------------------------------------ #
    def stage5_checkout(self, tenant_id: str, payoneer_url: str) -> dict[str, Any]:
        """Stage 5: Payoneer PAY_BY_LINK 5.000 EUR üret."""
        rec = self._get(tenant_id)
        if rec.state != TenantState.ACTIVE or rec.current_stage != Stage.STAGE_5_CHECKOUT:
            return {"ok": False, "reason": "wrong_stage", "stage": rec.current_stage.value}

        rec.payoneer_link = payoneer_url
        rec.current_stage = Stage.STAGE_6_PAYMENT_VERIFIED
        self._touch(rec)
        self._save()

        return {
            "ok": True,
            "stage": rec.current_stage.value,
            "payoneer_link": payoneer_url,
            "amount": PAYONEER_PAY_BY_LINK_AMOUNT,
            "currency": PAYONEER_PAY_BY_LINK_CURRENCY,
            "tenant_id": tenant_id,
        }

    # ------------------------------------------------------------------ #
    # Stage 6: Ödeme Teyidi & Alarm — Patron teyidi (/verifypayment → /onayla)
    # ------------------------------------------------------------------ #
    def stage6_payment_verified(
        self,
        tenant_id: str,
        payment_payload: dict[str, Any] | None = None,
        payment_reference: str = "",
    ) -> dict[str, Any]:
        """Stage 6: Ödeme teyidi — webhook YOK, patron teyidi.

        Ödeme patrona ulaştığında (manuel /verifypayment veya Payoneer panelinden)
        buraya düşer. Teslimat işçisi otomatik BAŞLAMAZ — patron /onayla ile
        Stage 7'ye geçer.
        """
        rec = self._get(tenant_id)
        if rec.state != TenantState.ACTIVE or rec.current_stage != Stage.STAGE_6_PAYMENT_VERIFIED:
            return {"ok": False, "reason": "wrong_stage", "stage": rec.current_stage.value}

        # Ödeme teyidi patronun Telegram komutuyla kaydedilir (webhook dinlenmez).
        rec.payment_verified = True
        rec.payment_confirmed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        # Ödeme teyit edildi ama teslimat işçisi patron onayıyla başlar.
        # Stage 7'e otomatik GEÇİLMEZ — patron /onayla komutuyla tetiklenir.
        rec.patron_approval_pending = True
        # current_stage STAGE_6_PAYMENT_VERIFIED'te kalır; patron onayıyla 7'e geçer.
        self._touch(rec)
        self._save()

        return {
            "ok": True,
            "stage": rec.current_stage.value,
            "payment_confirmed": True,
            "patron_approval_pending": True,
            "tenant_id": tenant_id,
            "message": "Ödeme alındı / teyit edildi. Teslimat işçisini başlatmak için patron onayı gerekli: /onayla TENANT_ID [CHAT_ID]",
        }

    # ------------------------------------------------------------------ #
    # Patron Onayı Köprüsü — Stage 6 → Stage 7
    # ------------------------------------------------------------------ #
    def set_customer_link(
        self, tenant_id: str, chat_id: int, domain: str
    ) -> dict[str, Any]:
        """Müşteri Telegram sohbet ID'sini ve domain'ini tenant'a bağla.

        Teslimat işçisi (stage 7) patron onayından sonra fulfillment_ready
        kurulumu için bu bilgiyi kullanır.
        """
        rec = self._get(tenant_id)
        rec.customer_chat_id = int(chat_id)
        rec.customer_domain = str(domain)
        self._touch(rec)
        self._save()
        return {
            "ok": True,
            "tenant_id": tenant_id,
            "customer_chat_id": rec.customer_chat_id,
            "customer_domain": rec.customer_domain,
        }

    def patron_approve_delivery(self, tenant_id: str) -> dict[str, Any]:
        """Patron onayıyla teslimat işçisini başlatır (Stage 6 → Stage 7).

        Sadece patron_approval_pending=True olan tenant'lar için çalışır.
        Onay verildiğinde stage 7'ye geçer ve müşteri sohbet/domain bilgisini döner.
        """
        rec = self._get(tenant_id)
        if (rec.patron_approved_at
                and rec.current_stage in (Stage.STAGE_7_VLA_DELIVERY, Stage.STAGE_8_SUBSCRIPTION)):
            return {
                "ok": True,
                "stage": rec.current_stage.value,
                "patron_approved_at": rec.patron_approved_at,
                "customer_chat_id": rec.customer_chat_id,
                "customer_domain": rec.customer_domain,
                "tenant_id": tenant_id,
                "idempotent": True,
                "message": "Patron onayı daha önce kaydedildi.",
            }
        if not rec.patron_approval_pending:
            return {
                "ok": False,
                "reason": "no_pending_approval",
                "stage": rec.current_stage.value,
                "tenant_id": tenant_id,
            }
        if not rec.payment_verified:
            return {
                "ok": False,
                "reason": "payment_not_verified",
                "stage": rec.current_stage.value,
                "tenant_id": tenant_id,
            }

        rec.patron_approval_pending = False
        rec.patron_approved_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
        )
        rec.current_stage = Stage.STAGE_7_VLA_DELIVERY
        self._touch(rec)
        self._save()

        return {
            "ok": True,
            "stage": rec.current_stage.value,
            "patron_approved_at": rec.patron_approved_at,
            "customer_chat_id": rec.customer_chat_id,
            "customer_domain": rec.customer_domain,
            "tenant_id": tenant_id,
            "message": "Patron onayı alındı — teslimat işçisi başlatılabilir.",
        }

    # ------------------------------------------------------------------ #
    # Stage 7: Akıllı VLA Teslimat Motoru — VLA + Margin Shield
    # ------------------------------------------------------------------ #
    def stage7_vla_delivery(
        self,
        tenant_id: str,
        domain: str,
        diagnostics: dict[str, Any] | None = None,
        demo_mode: bool = False,
        company: str = "",
    ) -> dict[str, Any]:
        """Stage 7: VLA teslimat motoru — sadece ödeme teyitli tenant'a.

        Kanıt (finansal shock) + Demo (önizleme) + Kurumsal Güven (NDA/SLA/fatura/escrow)
        teslimat motorunu çalıştırır. Her eylem audit_log'a yazılır ve geri alınabilir.
        """
        rec = self._get(tenant_id)
        if rec.state != TenantState.ACTIVE or rec.current_stage != Stage.STAGE_7_VLA_DELIVERY:
            return {"ok": False, "reason": "wrong_stage", "stage": rec.current_stage.value}

        if not rec.payment_verified:
            return {"ok": False, "reason": "payment_not_verified", "stage": rec.current_stage.value}

        if not rec.patron_approved_at:
            return {
                "ok": False,
                "reason": "patron_approval_required",
                "stage": rec.current_stage.value,
                "message": "Teslimat işçisi patron onayı bekliyor: /onayla TENANT_ID [CHAT_ID]",
            }

        from nirvana.vla_delivery import deliver_vla, margin_shield_check

        diag = diagnostics or {}

        # VLA teslimat — Kanıt + Demo + Kurumsal Güven paketiyle.
        delivery = deliver_vla(
            tenant_id=tenant_id,
            domain=domain,
            diagnostics=diag,
            revenue_eur=22000.0,
            demo_mode=demo_mode,
            company=company or domain,
        )

        # Margin Shield (deterministik finansal koruma).
        ms = margin_shield_check(
            diag.get("dom_ms", 0),
            diag.get("slow_count", 0),
            diag.get("bad_count", 0),
            22000.0,
        )

        rec.vla_delivered = True
        rec.vla_report_id = delivery.get("delivery_id", f"VLA-{tenant_id}-{domain}")
        rec.current_stage = Stage.STAGE_8_SUBSCRIPTION
        rec.subscription_expires_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 30 * 24 * 3600)
        )
        rec.subscription_mode = "active"
        self._touch(rec)
        self._save()

        return {
            "ok": delivery.get("status") == "delivered",
            "stage": rec.current_stage.value,
            "vla_report_id": rec.vla_report_id,
            "vla_delivered": True,
            "tenant_id": tenant_id,
            "demo_mode": demo_mode,
            "demo_url": delivery.get("demo_url"),
            "rollback_id": delivery.get("rollback_id"),
            "audit_id": delivery.get("audit_id"),
            "shock": delivery.get("shock"),
            "margin_shield": ms,
            "summary": delivery.get("summary"),
            "trust_pack": delivery.get("trust_pack"),
        }

    # ------------------------------------------------------------------ #
    # Stage 8: Abonelik & Müşteri Hafızası — PASSIVE mode + yenileme
    # ------------------------------------------------------------------ #
    def stage8_subscription(
        self,
        tenant_id: str,
        renew: bool = False,
    ) -> dict[str, Any]:
        """Stage 8: Abonelik yaşam döngüsü (active → passive → renew)."""
        rec = self._get(tenant_id)
        if rec.state != TenantState.ACTIVE or rec.current_stage != Stage.STAGE_8_SUBSCRIPTION:
            return {"ok": False, "reason": "wrong_stage", "stage": rec.current_stage.value}

        now = time.time()
        exp_ts = 0.0
        if rec.subscription_expires_at:
            try:
                exp_ts = time.mktime(time.strptime(rec.subscription_expires_at, "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                exp_ts = 0.0

        if renew and exp_ts <= now:
            rec.subscription_mode = "passive"
            rec.current_stage = Stage.STAGE_5_CHECKOUT
            self._touch(rec)
            self._save()
            return {
                "ok": True,
                "stage": rec.current_stage.value,
                "mode": "renewal_required",
                "message": "Yenileme ödemesi gerekli: yeni 5.000 EUR Payoneer linki üretin",
                "tenant_id": tenant_id,
            }

        if exp_ts > 0 and now > exp_ts:
            rec.subscription_mode = "passive"
            self._touch(rec)
            self._save()
            return {
                "ok": True,
                "stage": rec.current_stage.value,
                "mode": "passive",
                "message": "Abonelik süresi doldu — PASSIVE mod. Yeni ödemeyle devam edilebilir.",
                "tenant_id": tenant_id,
            }

        rec.state = TenantState.COMPLETED
        self._touch(rec)
        self._save()

        return {
            "ok": True,
            "stage": rec.current_stage.value,
            "mode": "active",
            "expires_at": rec.subscription_expires_at,
            "tenant_id": tenant_id,
            "message": "Abonelik aktif — müşteri hafızası ile devam ediyor",
        }

    # ------------------------------------------------------------------ #
    # Query helpers
    # ------------------------------------------------------------------ #
    def get_state(self, tenant_id: str) -> dict[str, Any]:
        rec = self._get(tenant_id)
        return rec.to_dict()

    def is_webchat_token_valid(self, token: str, tenant_id: str) -> bool:
        """HMAC-SHA256 token geçerliliğini ve tenant eşleşmesini doğrula."""
        rec = self._get(tenant_id)
        if rec.webchat_token != token:
            return False
        if rec.webchat_token_exp and time.time() > rec.webchat_token_exp:
            return False
        return True

    def add_customer_memory(self, tenant_id: str, key: str, value: Any) -> None:
        rec = self._get(tenant_id)
        rec.customer_memory[key] = value
        self._touch(rec)
        self._save()


# --------------------------------------------------------------------- #
# module-level helpers
# --------------------------------------------------------------------- #
_MACHINE: TenantStageMachine | None = None


def machine() -> TenantStageMachine:
    global _MACHINE
    if _MACHINE is None:
        _MACHINE = TenantStageMachine()
    return _MACHINE


def self_test() -> int:
    m = machine()
    tid = "test_tenant_self"

    # Stage 1
    r1 = m.stage1_signal(tid, "https://example.com", b"raw data", "example.com", {"dom_ms": 2500})
    assert r1["ok"] is True, r1
    assert r1["stage"] == Stage.STAGE_2_QUOTA.value

    # Stage 2
    r2 = m.stage2_quota(tid, 1)
    assert r2["ok"] is True, r2
    assert r2["stage"] == Stage.STAGE_3_DIAGNOSTIC.value

    # Stage 3
    r3 = m.stage3_diagnostic(tid, "example.com", 22000.0, 12)
    assert r3["ok"] is True, r3
    assert r3["stage"] == Stage.STAGE_4_WEBCHAT_HANDOFF.value

    # Stage 4
    r4 = m.stage4_webchat_handoff(tid, "example.com")
    assert r4["ok"] is True, r4
    assert r4["stage"] == Stage.STAGE_5_CHECKOUT.value
    assert r4["webchat_token"] is not None

    # Stage 5
    r5 = m.stage5_checkout(tid, "https://payoneer.com/pay/test")
    assert r5["ok"] is True, r5
    assert r5["stage"] == Stage.STAGE_6_PAYMENT_VERIFIED.value
    assert r5["amount"] == 5000

    # Stage 6 — patron ödeme teyidi (webhook yok)
    payload = {"amount": 5000, "currency": "EUR", "status": "ended", "reference": "ref-123"}
    secret = os_hmac_secret()
    sig = hmac.new(secret.encode(), json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()
    r6 = m.stage6_payment_verified(tid, payload, sig)
    assert r6["ok"] is True, r6
    # Otonom OLMAYAN tek adim: patron onayi (/onayla) -> Stage 7
    r6b = m.patron_approve_delivery(tid)
    assert r6b["ok"] is True, r6b
    assert r6b["stage"] == Stage.STAGE_7_VLA_DELIVERY.value

    # Stage 7
    r7 = m.stage7_vla_delivery(tid, "example.com", {"dom_ms": 2500, "slow_count": 1})
    assert r7["ok"] is True, r7
    assert r7["stage"] == Stage.STAGE_8_SUBSCRIPTION.value

    # Stage 8
    r8 = m.stage8_subscription(tid)
    assert r8["ok"] is True, r8
    assert r8["mode"] == "active"

    print("STAGE_MACHINE SELF-TEST OK: 8-stage per-tenant flow complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())