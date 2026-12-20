"""E-posta onay/İADE kanalı + tek yetkili mutasyon regresyon testleri (çevrimdışı)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import config
import owner_email as oe


def _isolate(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("nirvana.registry.STATE_DIR", state_dir)
    monkeypatch.setattr(config, "APPROVAL_LINK_SECRET", "test-approval-secret-xyz")
    monkeypatch.setattr(config, "TENANT_STAGE_HMAC_SECRET", "test-stage-secret-xyz", raising=False)
    monkeypatch.setattr(config, "OWNER_EMAIL", "fevzicanaytekin@gmail.com", raising=False)
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "http://127.0.0.1:8765", raising=False)
    return state_dir


def test_token_roundtrip_tamper_expiry(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    tok = oe.sign_action_token(tenant_id="tenant_x", domain="x.com", chat_id=5, action="approve")
    ok, payload, reason = oe.verify_action_token(tok, expected_action="approve")
    assert ok and payload["t"] == "tenant_x" and payload["c"] == 5 and reason == "ok"
    assert oe.verify_action_token(tok, expected_action="refund")[0] is False
    bad = tok[:-1] + ("0" if tok[-1] != "0" else "1")
    assert oe.verify_action_token(bad)[0] is False
    expired = oe.sign_action_token(tenant_id="tenant_x", domain="x.com", chat_id=5,
                                   action="approve", ttl=60, now=1)
    ok_exp, _p, why = oe.verify_action_token(expired)
    assert ok_exp is False and why == "expired"


def test_single_use_link_executes_once(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    calls = []

    def _fake_apply(payload, *, source):
        calls.append((payload, source))
        return {"ok": True, "tenant_id": payload["t"], "action": payload["a"],
                "domain": payload["d"], "chat_id": payload["c"], "source": source,
                "reason": ""}

    monkeypatch.setattr(oe, "_apply_action", _fake_apply)
    monkeypatch.setattr(oe, "_send_action_confirmation", lambda out: None)
    links = oe.approval_links("tenant_x", domain="x.com", chat_id=77, reference="ref-1")
    assert "/owner/approval?token=" in links["approve_url"]
    assert "/owner/refund?token=" in links["refund_url"]
    r1 = oe.execute_owner_action(links["approve_token"], expected_action="approve")
    assert r1["ok"] is True and len(calls) == 1 and calls[0][1] == "signed_link"
    r2 = oe.execute_owner_action(links["approve_token"], expected_action="approve")
    assert r2["ok"] is False and r2["reason"] == "already_used" and len(calls) == 1


def test_notify_email_has_tenant_domain_5000_payoneer_and_links(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    captured = {}

    def _fake_send(subject, text, html=None, *, to_addr=None, kind="owner"):
        captured.update(subject=subject, text=text, html=html,
                        to=to_addr or config.OWNER_EMAIL, kind=kind)
        return {"ok": True, "sent": True, "transport": "smtp", "detail": "sent",
                "to": to_addr or config.OWNER_EMAIL, "eml": "x.eml"}

    monkeypatch.setattr(oe, "send_owner_email", _fake_send)
    res = oe.notify_payment_approval_email(
        "tenant_live_x", domain="ornek.com.tr", chat_id=990000001,
        reference="PAY-5000-REF", amount_eur=5000.0)
    assert res["sent"] is True
    assert captured["to"] == "fevzicanaytekin@gmail.com"
    text = captured["text"]
    for needle in ("tenant_live_x", "ornek.com.tr", "5.000,00 EUR", "PAY-5000-REF",
                   "/owner/approval?token=", "/owner/refund?token="):
        assert needle in text, needle
    pending = oe.pending_for("tenant_live_x")
    assert pending["approve_token"] and pending["refund_token"]
    assert pending["chat_id"] == 990000001


def test_smtp_transport_marks_sent_and_writes_eml(tmp_path, monkeypatch):
    state_dir = _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "SMTP_PASSWORD", "app-password")
    monkeypatch.setattr(config, "SMTP_USER", "hello@devsolvev2.com")
    monkeypatch.setattr(config, "SMTP_FROM", "hello@devsolvev2.com")
    sent_box = []

    def _fake_smtp(msg, *, host, port, user, password):
        sent_box.append((host, port, user, msg["Subject"], msg["To"]))

    monkeypatch.setattr(oe, "_smtp_send", _fake_smtp)
    res = oe.send_owner_email("Konu", "Govde", kind="test")
    assert res["sent"] is True and res["transport"] == "smtp"
    assert sent_box and sent_box[0][4] == "fevzicanaytekin@gmail.com"
    assert list((state_dir / "email_outbox").glob("*.eml"))


def test_email_reply_path_disabled_web_link_only(tmp_path, monkeypatch):
    """IMAP yanıt okuma KALDIRILDI — tek meşru onay/iade kanalı imzalı web linki."""
    _isolate(tmp_path, monkeypatch)
    # poll_owner_replies artık hiç ağ bağlantısı açmaz (fail-open disabled).
    assert oe.poll_owner_replies(timeout=1.0)["reason"] == "imap_disabled_web_link_only"
    # Yanıt e-postası mutasyonu artık reddedilir (NotImplementedError).
    try:
        oe.approve_by_email_reply("tenant_x", "approve",
                                  sender="Fevzi <fevzicanaytekin@gmail.com>",
                                  message_id="m1")
    except NotImplementedError:
        pass
    else:
        raise AssertionError("approve_by_email_reply kaldirilmaliydi (web-link-only politika)")


def test_telegram_onayla_and_iade_do_not_mutate(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    import telegram_sales_bot as bot

    monkeypatch.setattr(bot, "_is_owner", lambda cid: True)
    monkeypatch.setattr(bot, "_financial_owner", lambda upd: True)
    called = {"approve": 0}

    class _SM:
        @staticmethod
        def get_state(tid):
            return {"customer_chat_id": 0, "customer_domain": "x.com"}

    class _FakeOrch:
        _state = {"tenants": {"tenant_x": {"payment_confirmed": True}}}
        _stage_machine = _SM()

        def approve_delivery(self, *a, **kw):
            called["approve"] += 1
            raise AssertionError("Telegram /onayla APPROVE ETMEMELI")

    import nirvana.b2b_orchestrator as bo
    monkeypatch.setattr(bo, "orchestrator", lambda: _FakeOrch())
    monkeypatch.setattr(oe, "notify_payment_approval_email",
                        lambda *a, **kw: {"sent": True, "to": config.OWNER_EMAIL})
    monkeypatch.setattr(oe, "request_refund_email",
                        lambda *a, **kw: {"sent": True, "to": config.OWNER_EMAIL,
                                          "tenant_id": "tenant_x", "domain": "x.com"})

    async def _run():
        replies = []

        async def _reply(text, *a, **kw):
            replies.append(str(text))
            return SimpleNamespace(message_id=1)

        owner_id = 12345
        upd = SimpleNamespace(
            effective_chat=SimpleNamespace(id=owner_id, type="private"),
            effective_user=SimpleNamespace(id=owner_id),
            message=SimpleNamespace(text="/onayla tenant_x", reply_text=_reply),
        )
        await bot.cmd_onayla(upd, SimpleNamespace(args=["tenant_x"], bot=None))
        upd2 = SimpleNamespace(
            effective_chat=SimpleNamespace(id=owner_id, type="private"),
            effective_user=SimpleNamespace(id=owner_id),
            message=SimpleNamespace(text="/iade 990000001", reply_text=_reply),
        )
        await bot.cmd_iade(upd2, SimpleNamespace(args=["990000001"], bot=None))
        return replies

    replies = asyncio.run(_run())
    assert called["approve"] == 0
    assert any("E-POSTA" in r or "e-posta" in r for r in replies)
    assert any("İADE" in r for r in replies)

