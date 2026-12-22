from __future__ import annotations

from urllib.parse import urlencode

import config
import owner_email
import telegram_sessions
from nirvana import b2b_orchestrator, delivery_worker, stage_machine


def _setup_paid_tenant(
    tmp_path, monkeypatch, tenant_id="tenant_approval", chat_id=905001, link_customer=True
):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("nirvana.registry.STATE_DIR", state_dir)
    monkeypatch.setattr(telegram_sessions, "PATH", state_dir / "telegram_sessions.json")
    monkeypatch.setattr(config, "APPROVAL_LINK_SECRET", "test-approval-secret")
    monkeypatch.setattr(config, "TENANT_STAGE_HMAC_SECRET", "test-stage-secret", raising=False)
    monkeypatch.setattr(config, "TELEGRAM_OWNER_CHAT_ID", "12345", raising=False)
    monkeypatch.setattr(stage_machine, "_MACHINE", None)
    monkeypatch.setattr(b2b_orchestrator, "_ORCHESTRATOR", None)

    orch = b2b_orchestrator.orchestrator()
    orch._stage_machine._records[tenant_id] = stage_machine.TenantStageRecord(
        tenant_id=tenant_id,
        current_stage=stage_machine.Stage.STAGE_6_PAYMENT_VERIFIED,
        state=stage_machine.TenantState.ACTIVE,
        patron_approval_pending=True,
        customer_chat_id=chat_id if link_customer else None,
        customer_domain="approval.example" if link_customer else None,
    )
    orch._stage_machine._save()
    orch._state = {
        "tenants": {tenant_id: {"domain": "approval.example"}},
        "metrics": {"total_processed": 0, "total_delivered": 0, "errors": 0},
    }
    b2b_orchestrator._save_pipeline_state(orch._state)
    telegram_sessions.touch_start(chat_id, company="approval.example", turkish=False)
    return orch, tenant_id, chat_id, "approval.example"


def _capture_owner_mail(monkeypatch):
    messages = []

    def fake_mail(tenant_id, **kwargs):
        messages.append((tenant_id, kwargs))
        return {
            "ok": True,
            "sent": True,
            "transport": "smtp",
            "detail": "sent",
            "to": config.OWNER_EMAIL,
        }

    monkeypatch.setattr(owner_email, "notify_payment_approval_email", fake_mail)
    return messages


def test_real_stage6_payment_verification_sends_owner_approval_email(
    tmp_path, monkeypatch
):
    orch, tenant_id, chat_id, domain = _setup_paid_tenant(
        tmp_path, monkeypatch, link_customer=False
    )
    monkeypatch.setattr(config, "OWNER_EMAIL", "owner@example.test", raising=False)
    monkeypatch.setattr(config, "SMTP_USER", "sender@example.test", raising=False)
    monkeypatch.setattr(config, "SMTP_FROM", "sender@example.test", raising=False)
    monkeypatch.setattr(config, "SMTP_PASSWORD", "test-app-password", raising=False)
    smtp_messages = []
    monkeypatch.setattr(
        owner_email,
        "_smtp_send",
        lambda msg, **kwargs: smtp_messages.append((msg, kwargs)),
    )
    monkeypatch.setattr(
        "nirvana.telegram_notify._telegram_backup_async",
        lambda *args, **kwargs: {"queued": False, "reason": "not_configured"},
    )

    result = orch.stage6_payment_verified(
        tenant_id,
        payment_info={"amount": 5000, "currency": "EUR", "reference": "SETTLED-905001"},
        chat_id=chat_id,
        domain=domain,
    )

    assert result["ok"] is True
    assert result["payment_notification"]["email"]["sent"] is True
    assert len(smtp_messages) == 1
    assert smtp_messages[0][0]["To"] == "owner@example.test"
    assert "approval.example" in smtp_messages[0][0].get_body().get_content()
    assert f"/owner/approval?token=" in smtp_messages[0][0].get_body().get_content()
    assert owner_email.pending_for(tenant_id)["sent"] is True
    assert list((tmp_path / "state" / "email_outbox").glob("*.eml"))
    stage = orch._stage_machine.get_state(tenant_id)
    assert stage["current_stage"] == "stage_6_payment_verified"
    assert stage["patron_approval_pending"] is True
    assert stage["patron_approved_at"] is None
    assert stage["customer_chat_id"] == chat_id
    assert stage["customer_domain"] == domain
    assert telegram_sessions.fulfillment_ready(chat_id) is False


def test_telegram_settlement_verification_uses_stage6_owner_email(
    tmp_path, monkeypatch
):
    orch, tenant_id, chat_id, domain = _setup_paid_tenant(
        tmp_path, monkeypatch, tenant_id="tenant_telegram", chat_id=905004,
        link_customer=False,
    )
    messages = _capture_owner_mail(monkeypatch)
    monkeypatch.setattr(
        "nirvana.telegram_notify._telegram_backup_async",
        lambda *args, **kwargs: {"queued": False, "reason": "not_configured"},
    )
    telegram_sessions.mark_payment(chat_id)
    telegram_sessions._put(
        chat_id,
        payment_request={"amount": 5000, "currency": "EUR", "reference": "payment-request"},
    )
    monkeypatch.setattr(
        "telegram_sales_bot._financial_owner", lambda _update: True
    )
    import telegram_sales_bot
    from types import SimpleNamespace
    monkeypatch.setattr(
        telegram_sales_bot, "_briefs",
        {chat_id: {"host": domain, "tenant_id": tenant_id}},
    )

    replies = []

    async def reply_text(text, *args, **kwargs):
        replies.append(text)

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=12345),
        message=SimpleNamespace(reply_text=reply_text),
    )
    context = SimpleNamespace(
        args=[str(chat_id), "5000", "EUR", "SETTLED-905004", tenant_id]
    )

    import asyncio
    asyncio.run(telegram_sales_bot.cmd_verifypayment(update, context))

    assert len(messages) == 1
    assert messages[0][0] == tenant_id
    assert messages[0][1]["chat_id"] == chat_id
    assert messages[0][1]["domain"] == domain
    assert any("gönderildi" in reply for reply in replies)
    stage = orch._stage_machine.get_state(tenant_id)
    assert stage["current_stage"] == "stage_6_payment_verified"
    assert stage["patron_approval_pending"] is True
    assert stage["patron_approved_at"] is None
    assert telegram_sessions.fulfillment_ready(chat_id) is False


def test_telegram_notification_is_async_owner_fallback_on_email_failure(monkeypatch):
    from nirvana import telegram_notify

    monkeypatch.setattr(config, "TELEGRAM_OWNER_CHAT_ID", "12345", raising=False)
    monkeypatch.setattr(
        owner_email,
        "notify_payment_approval_email",
        lambda *args, **kwargs: {"ok": False, "sent": False, "detail": "smtp unavailable"},
    )
    backups = []
    monkeypatch.setattr(
        telegram_notify,
        "_telegram_backup_async",
        lambda chat_id, text: backups.append((chat_id, text))
        or {"queued": True, "chat_id": chat_id, "blocking": False},
    )

    result = telegram_notify.notify_payment_confirmed(
        "tenant_backup", "SETTLED-BACKUP", "JOB-BACKUP", chat_id=9000001
    )

    assert result["ok"] is False
    assert result["reason"] == "approval_email_not_sent"
    assert backups and backups[0][0] == "12345"
    assert result["telegram"]["blocking"] is False


def test_signed_owner_approval_queues_four_jobs_only_after_approval(
    tmp_path, monkeypatch
):
    _orch, tenant_id, chat_id, domain = _setup_paid_tenant(tmp_path, monkeypatch)
    _capture_owner_mail(monkeypatch)
    monkeypatch.setattr(
        "nirvana.telegram_notify._telegram_backup_async",
        lambda *args, **kwargs: {"queued": False, "reason": "not_configured"},
    )
    monkeypatch.setattr(b2b_orchestrator, "_trigger_delivery_worker", lambda: None)
    monkeypatch.setattr(
        "core.whitelabel_provision.provision_paid_chat",
        lambda *args, **kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        "workers.onboarding_worker.dispatch_welcome",
        lambda *args, **kwargs: {"ok": True},
    )

    b2b_orchestrator.orchestrator().stage6_payment_verified(
        tenant_id,
        payment_info={"amount": 5000, "currency": "EUR", "reference": "SETTLED-905001"},
    )
    pending = b2b_orchestrator.orchestrator()._stage_machine.get_state(tenant_id)
    assert pending["current_stage"] == "stage_6_payment_verified"
    assert pending["patron_approval_pending"] is True
    assert pending["patron_approved_at"] is None
    assert telegram_sessions.fulfillment_ready(chat_id) is False
    first_job = delivery_worker.start_job(chat_id, domain, "infra-sweep")
    assert first_job["ok"] is True
    before_approval = delivery_worker.run_batch(notify=False)
    assert before_approval["delivered"] == 0
    assert delivery_worker.get_job(first_job["job"]["job_id"])["status"] == "awaiting_payment"

    links = owner_email.approval_links(
        tenant_id, domain=domain, chat_id=chat_id, reference="SETTLED-905001"
    )
    import webchat_server
    from fastapi.testclient import TestClient

    monkeypatch.setattr(webchat_server, "app", None)
    client = TestClient(webchat_server._lazy_app())
    confirmation = client.get("/owner/approval", params={"token": links["approve_token"]})
    assert confirmation.status_code == 200
    assert "action='/owner/approval'" in confirmation.text

    response = client.post(
        "/owner/approval",
        content=urlencode({"token": links["approve_token"]}),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200

    stage = b2b_orchestrator.orchestrator()._stage_machine.get_state(tenant_id)
    tenant = b2b_orchestrator._load_pipeline_state()["tenants"][tenant_id]
    jobs = [
        job for job in delivery_worker.load_jobs()
        if int(job.get("chat_id") or 0) == chat_id and job.get("domain") == domain
    ]
    assert stage["patron_approved_at"]
    assert stage["current_stage"] == "stage_7_vla_delivery"
    assert tenant["delivery_approved"] is True
    assert telegram_sessions.fulfillment_ready(chat_id) is True
    assert {job["service"] for job in jobs} == {
        "infra-sweep", "contact-audit", "renewal-monitor", "vla-audit"
    }
    assert len(jobs) == 4
    assert all(job["status"] == "queued" for job in jobs)
    repeated = delivery_worker.ensure_job(chat_id, domain, "infra-sweep")
    assert repeated["ok"] is True
    assert repeated["created"] is False
    assert len([
        job for job in delivery_worker.load_jobs()
        if int(job.get("chat_id") or 0) == chat_id and job.get("domain") == domain
    ]) == 4


def test_signed_refund_closes_gate_and_cancels_active_jobs(tmp_path, monkeypatch):
    _orch, tenant_id, chat_id, domain = _setup_paid_tenant(
        tmp_path, monkeypatch, tenant_id="tenant_refund", chat_id=905002
    )
    _capture_owner_mail(monkeypatch)
    monkeypatch.setattr(
        "nirvana.telegram_notify._telegram_backup_async",
        lambda *args, **kwargs: {"queued": False, "reason": "not_configured"},
    )
    monkeypatch.setattr(b2b_orchestrator, "_trigger_delivery_worker", lambda: None)
    monkeypatch.setattr(
        "core.whitelabel_provision.provision_paid_chat",
        lambda *args, **kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        "workers.onboarding_worker.dispatch_welcome",
        lambda *args, **kwargs: {"ok": True},
    )
    b2b_orchestrator.orchestrator().stage6_payment_verified(
        tenant_id,
        payment_info={"amount": 5000, "currency": "EUR", "reference": "SETTLED-905002"},
    )
    approval = owner_email.approval_links(
        tenant_id, domain=domain, chat_id=chat_id, reference="SETTLED-905002"
    )
    assert owner_email.execute_owner_action(
        approval["approve_token"], expected_action="approve"
    )["ok"] is True

    refund = owner_email.approval_links(
        tenant_id, domain=domain, chat_id=chat_id, reference="REFUND-905002"
    )
    import webchat_server
    from fastapi.testclient import TestClient

    monkeypatch.setattr(webchat_server, "app", None)
    response = TestClient(webchat_server._lazy_app()).post(
        "/owner/refund",
        content=urlencode({"token": refund["refund_token"]}),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    assert telegram_sessions.fulfillment_ready(chat_id) is False
    assert telegram_sessions.is_refunded(chat_id) is True
    assert all(
        job["status"] == "cancelled"
        for job in delivery_worker.load_jobs()
        if int(job.get("chat_id") or 0) == chat_id
    )
    assert b2b_orchestrator._load_pipeline_state()["tenants"][tenant_id]["is_refunded"] is True
    assert delivery_worker.run_batch(notify=False)["delivered"] == 0


def test_refund_during_service_stops_worker_at_safe_point(tmp_path, monkeypatch):
    _setup_paid_tenant(tmp_path, monkeypatch, tenant_id="tenant_midrun", chat_id=905003)
    monkeypatch.setattr(telegram_sessions, "fulfillment_ready", lambda _chat: True)
    job = delivery_worker.start_job(905003, "midrun.example", "infra-sweep")["job"]

    def refund_after_current_service(_job):
        telegram_sessions.mark_refund(905003)
        delivery_worker.cancel_jobs_for_chat(905003, reason="owner_refund")
        return {"status": "ok", "findings": ["current check finished"]}

    monkeypatch.setattr(delivery_worker, "run_service", refund_after_current_service)
    result = delivery_worker.run_batch(notify=False)

    assert result["delivered"] == 0
    assert delivery_worker.get_job(job["job_id"])["status"] == "cancelled"
    assert delivery_worker.reports_for_chat(905003) == []
