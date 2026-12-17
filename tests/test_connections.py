"""Gerçek bağlantı doğrulama testleri (offline).

Kapsam: modüller -> workers/ -> webchat_server.py -> Oracle/GitHub köprüleri.
Hiçbir test sabit/stub davranışı kabul etmez; çağrılar gerçek modüllere gider.
"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import config

ROOT = Path(config.ROOT)


def test_pipeline_event_dispatcher_is_real_bus():
    import pipeline_loader as pl

    mod = pl.load()
    bus = mod.bus
    assert hasattr(bus, "on") and hasattr(bus, "emit") and hasattr(bus, "emit_sync")

    async def _run():
        async def _boom(payload):
            raise RuntimeError("boom")

        async def _ok(payload):
            return payload.get("event")

        bus.on("conn-probe", _boom)
        bus.on("conn-probe", _ok)
        return await bus.emit("conn-probe", {"a": 1})

    out = asyncio.run(_run())
    assert out["handled"] == 2 and out["ok"] == 1 and out["failed"] == 1
    sync_out = pl.emit_sync("conn-probe-sync", {"a": 1})
    assert sync_out["event"] == "conn-probe-sync"


def test_delivery_pipeline_wired_to_delivery_worker(monkeypatch, tmp_path):
    import task_queue
    from nirvana import delivery_worker as dw
    from workers import delivery_pipeline as dp

    monkeypatch.setattr(task_queue, "PATH", tmp_path / "tq.db")
    depth = dp.queue_depth()
    assert isinstance(depth, dict) and "delivery" in depth and "task_queue" in depth
    rep = {"report_id": "RPT-CONN-1", "job_id": "JOB-CONN-1", "chat_id": 4242,
           "domain": "ornek.com.tr", "service": "infra-sweep", "status": "ok"}
    assert dp.verify(rep) is True
    assert "RPT-CONN-1" in dw.report_text(rep)
    assert dp.verify({"report_id": ""}) is False


def test_onboarding_worker_wired_to_agent_and_sessions():
    import telegram_sessions as ts
    from nirvana import onboarding_agent as oa
    from workers import onboarding_worker as ow

    assert callable(oa.packet_for) and callable(ts.fulfillment_ready)
    assert isinstance(ow.pending_chats(), list)
    # ödeme kapısı kapalı sohbete paket gitmez (ağ/Telegram çağrısı yok)
    res = ow.dispatch_welcome(987654321, notify=False)
    assert res.get("sent") is False
    assert res.get("reason") == "gate_closed_or_empty"
    st = ow.status()
    assert isinstance(st.get("pending"), int)


def test_b2b_orchestrator_methods_and_dynamic_service_selection():
    from nirvana import b2b_orchestrator as bo

    for name in ("approve_delivery", "stage7_vla_delivery", "stage8_subscription",
                 "run_full_flow"):
        assert callable(getattr(bo.B2BOrchestrator, name, None)), name
    assert bo._get_delivery_service({}) == "infra-sweep"
    assert bo._get_delivery_service({"current_stage": "stage_7_vla_delivery"}) == "vla-audit"
    assert bo._get_delivery_service({"delivery_service": "contact-audit"}) == "contact-audit"
    src = (ROOT / "nirvana" / "b2b_orchestrator.py").read_text(encoding="utf-8")
    assert "workers import onboarding_worker" in src


def test_webchat_server_wired_to_core_chat_handler_and_workers():
    from api import chat_handler as ch
    import webchat_server as ws

    app = ws._lazy_app()
    routes = {r.path for r in app.routes}
    assert {"/health", "/workers", "/ws/{sid}"} <= routes
    snap = ch.health_snapshot()
    assert snap["ok"] is True and snap["ws_route"] is True
    src = (ROOT / "webchat_server.py").read_text(encoding="utf-8")
    assert "from workers import delivery_pipeline" in src
    assert "from workers import onboarding_worker" in src
    assert '"dom_ms": 1800' not in src
    assert '"profit": 22000' not in src


def test_webchat_api_uses_server_brain_not_canned_reply():
    src = (ROOT / "nirvana" / "webchat_api.py").read_text(encoding="utf-8")
    assert "from webchat_server import _brain_reply" in src
    assert "Merhaba! {msg.agency" not in src


def test_oracle_dispatch_hub_targets_existing_workflows():
    spec = importlib.util.spec_from_file_location(
        "dispatch_hub_conn", str(ROOT / "oracle" / "dispatch_hub.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    wf_dir = ROOT / ".github" / "workflows"
    missing = [wf for wf in mod.DISPATCH_MATRIX if not (wf_dir / wf).exists()]
    assert missing == [], missing
    assert str(mod.REPO) and isinstance(mod._token(), str)


def test_github_orchestrator_and_queue_fuel_guard_wired():
    import inspect

    from nirvana import github_orchestrator as go
    from nirvana import queue_fuel_guard as qfg

    assert go.GITHUB_API == "https://api.github.com"
    assert callable(go.dispatch_workflow) and callable(go.dispatch_event)
    assert "github_orchestrator" in inspect.getsource(qfg)
    assert isinstance(go.run_batch(), dict)


def test_workers_wired_into_oracle_units_and_install():
    inst = (ROOT / "oracle" / "nirvana_oracle_install.sh").read_text(encoding="utf-8")
    assert "workers/delivery_pipeline.py" in inst and "workers/onboarding_worker.py" in inst
    svc = (ROOT / "oracle" / "nirvana-deliveryworker.service").read_text(encoding="utf-8")
    assert "workers.delivery_pipeline" in svc and "workers.onboarding_worker" in svc


def test_inbound_magnet_bridges_have_no_stub():
    from nirvana import inbound_magnet as im

    diag = im.self_serve_diagnostic("")
    assert diag["enabled"] is False and diag["reason"] == "tenant_id_required"
    card = im.generate_proof_card("ornek.com.tr", {"dom_ms": 2500, "slow_count": 1, "bad_count": 2})
    assert card["enabled"] is True and "VLA Anlık Kayıp Kartı" in card["proof_card"]["card_text"]
    assert im.generate_proof_card("ornek.com.tr")["reason"] == "measurement_required"
    assert "stub" not in (im.self_serve_diagnostic.__doc__ or "").lower()


def test_slot_gate_and_financial_loss_have_no_fake_defaults(monkeypatch, tmp_path):
    from nirvana import financial_loss_engine as fl
    from nirvana import registry
    from nirvana import slot_gate

    monkeypatch.setattr(registry, "STATE_DIR", tmp_path)
    slot_src = (ROOT / "nirvana" / "slot_gate.py").read_text(encoding="utf-8")
    assert "Acme Engineering" not in slot_src and "acme.example" not in slot_src
    out = slot_gate.run_batch(row={"company": "Test Firma", "host": "test-firma.com.tr",
                                   "report_id": "R1"}, chat_id=77)
    assert out["row"]["company"] == "Test Firma"
    loss = fl.run_batch(in_name="state-not-present-conn.json")
    assert loss["measured_targets"] == 0 and loss["loss_band_pct"] == ""

