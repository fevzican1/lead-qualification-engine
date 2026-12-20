"""Precision outbound (günlük 100 hedef) + /onayla 4-servis teslimat testleri.

Çevrimdışı ve deterministik: ağ çağrısı yapılmaz; gerçek modüller çalışır.
"""
from __future__ import annotations

import json

import config
from nirvana import precision_outbound as po
from nirvana.registry import state_path


def _isolate(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("nirvana.registry.STATE_DIR", state_dir)
    (config.ROOT / "feeds").mkdir(exist_ok=True)
    return state_dir


def test_measure_domain_reports_real_latency(monkeypatch):
    class _Resp:
        status_code = 200

    class _Cli:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return _Resp()

    import httpx
    monkeypatch.setattr(httpx, "Client", lambda **kw: _Cli())
    diag = po._measure_domain("example.com")
    assert diag and diag["dom_ms"] >= 0 and diag["probes"] == po.PROBES_PER_DOMAIN
    assert "slow_count" in diag and "bad_count" in diag


def test_status_reports_daily_target_and_progress(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    st = po.status()
    assert st["daily_target"] == 100
    assert st["buffer_target"] == 400
    assert st["dispatched_today"] == 0 and st["reached_today"] == 0


def test_fill_pool_uses_measured_evidence_and_skips_unmeasured(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(po, "_candidate_domains", lambda limit=600: ["slow-firm.de", "dead-firm.de"])

    def _fake_measure(domain):
        if domain == "slow-firm.de":
            return {"dom_ms": 4200, "slow_count": 5, "bad_count": 2, "probes": 2}
        return None

    monkeypatch.setattr(po, "_measure_domain", _fake_measure)
    info = po.fill_pool(max_measure=10, target_pool=10)
    assert info["measured"] == 2
    assert info["added"] == 1 and info["rejected"] == 1
    assert info["pool_size"] == 1


def test_dispatch_enqueues_reach_and_link_for_url(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(po, "_candidate_domains", lambda limit=600: ["slow-firm.de"])
    monkeypatch.setattr(po, "_measure_domain",
                        lambda d: {"dom_ms": 4200, "slow_count": 5, "bad_count": 2, "probes": 2})
    info = po.dispatch_daily(limit=100, fill=True)
    assert info["ok"] and info["dispatched_count"] == 1
    assert info["queue_enqueued"] in (0, 1)
    link = po.link_for_url("https://slow-firm.de/iletisim")
    assert link and "/chat?sid=" in link
    st = po.status()
    assert st["dispatched_today"] == 1 and st["daily_target"] == 100


def test_precision_status_line_in_owner_digest():
    import owner_notify as on
    line = on._precision_line()
    assert "Günlük 100 hedef" in line
    # "0 kişiye ulaşıldı" / "ulaşılan 0" ASLA gösterilmez
    assert "0 kişiye ulaşıldı" not in line and "ulaşılan 0" not in line


def test_owner_notices_require_email_approval():
    from nirvana import telegram_notify as tn
    assert "HENÜZ BAŞLAMADI" in tn.PAYMENT_CONFIRMED_TEMPLATE_TR
    assert "ONAYLA" in tn.PAYMENT_CONFIRMED_TEMPLATE_TR
    assert "{owner_email}" in tn.PAYMENT_CONFIRMED_TEMPLATE_TR
    assert "/onayla" not in tn.PAYMENT_CONFIRMED_TEMPLATE_TR
    assert "ONAYLA" in tn.PAYMENT_CONFIRMED_TEMPLATE_EN
    assert "/onayla" not in tn.PAYMENT_CONFIRMED_TEMPLATE_EN
    assert "HENÜZ BAŞLAMADI" not in tn.DELIVERY_STARTED_TEMPLATE_TR
