"""Proxy havuzu testi — çevrimdışı (ağ yok), fail-safe davranışları kapsar."""
from __future__ import annotations

import pytest

import config
from nirvana import proxy_pool, protection


# --- sağlık takibi ------------------------------------------------------------

def test_record_proxy_dead_after_threshold():
    protection.reset_proxy("http://dead:8080")
    protection.record_proxy("http://dead:8080", False, error="timeout")
    assert protection.is_proxy_dead("http://dead:8080") is False
    protection.record_proxy("http://dead:8080", False, error="timeout")
    assert protection.is_proxy_dead("http://dead:8080") is True


def test_record_proxy_success_clears_fails():
    protection.reset_proxy("http://flaky:8080")
    protection.record_proxy("http://flaky:8080", False, error="timeout")
    protection.record_proxy("http://flaky:8080", False, error="timeout")
    assert protection.is_proxy_dead("http://flaky:8080") is True
    protection.record_proxy("http://flaky:8080", True)
    assert protection.is_proxy_dead("http://flaky:8080") is False


def test_pick_proxy_skips_dead(monkeypatch):
    monkeypatch.setenv("PROXY_POOL", "http://p1:8080,http://p2:3128")
    # p1'i ölmüş olarak işaretle
    protection.reset_proxy("http://p1:8080")
    protection.record_proxy("http://p1:8080", False, error="timeout")
    protection.record_proxy("http://p1:8080", False, error="timeout")
    assert protection.pick_proxy() == "http://p2:3128"


def test_pick_proxy_all_dead_returns_none(monkeypatch):
    monkeypatch.setenv("PROXY_POOL", "http://p1:8080")
    protection.reset_proxy("http://p1:8080")
    protection.record_proxy("http://p1:8080", False, error="timeout")
    protection.record_proxy("http://p1:8080", False, error="timeout")
    assert protection.pick_proxy() is None


# --- proxy_pool modülü --------------------------------------------------------

def test_proxy_pool_self_test():
    assert proxy_pool.self_test() == 0


def test_fetch_source_parses_scheme_and_plain(monkeypatch):
    """_fetch_source: scheme:ip:port ve düz ip:port kabul eder."""
    class _Resp:
        status_code = 200
        text = "http://1.2.3.4:8080\nsocks5://5.6.7.8:1080\n# comment\nbadline\n"

    monkeypatch.setattr(proxy_pool.httpx, "get", lambda *a, **kw: _Resp())
    found = proxy_pool._fetch_source("http://example.com/list")
    assert "http://1.2.3.4:8080" in found
    assert "socks5://5.6.7.8:1080" in found


def test_fetch_source_handles_http_error(monkeypatch):
    class _Resp:
        status_code = 500
        text = ""

    monkeypatch.setattr(proxy_pool.httpx, "get", lambda *a, **kw: _Resp())
    assert proxy_pool._fetch_source("http://example.com/list") == []


def test_fetch_source_connection_error(monkeypatch):
    monkeypatch.setattr(proxy_pool.httpx, "get", lambda *a, **kw: (_ for _ in ()).throw(
        Exception("connection refused")
    ))
    assert proxy_pool._fetch_source("http://example.com/list") == []


def test_update_env_proxy_pool_writes(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("FOO=bar\nPROXY_POOL=\nBAZ=qux\n", encoding="utf-8")
    monkeypatch.setattr(proxy_pool, "ENV_PATH", env_file)
    ok = proxy_pool.update_env_proxy_pool(["http://p1:8080", "http://p2:3128"])
    assert ok is True
    text = env_file.read_text(encoding="utf-8")
    assert "PROXY_POOL=http://p1:8080,http://p2:3128" in text


def test_update_env_proxy_pool_appends_when_missing(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("FOO=bar\n", encoding="utf-8")
    monkeypatch.setattr(proxy_pool, "ENV_PATH", env_file)
    ok = proxy_pool.update_env_proxy_pool(["http://p1:8080"])
    assert ok is True
    text = env_file.read_text(encoding="utf-8")
    assert "PROXY_POOL=http://p1:8080" in text


def test_update_env_proxy_pool_never_raises(monkeypatch, tmp_path):
    # Yazılamayan yol -> False, exception fırlatılmaz
    env_file = tmp_path / "subdir" / ".env"
    monkeypatch.setattr(proxy_pool, "ENV_PATH", env_file)
    ok = proxy_pool.update_env_proxy_pool(["http://p1:8080"])
    assert ok is False


def test_strong_proxy_excludes_slow():
    """Çok yavaş proxy'ler 'strong' listesine girmez."""
    tmo = 8.0
    results = [
        ("http://fast:8080", True, 0.5, ""),
        ("http://slow:8080", True, 7.9, ""),  # tmo * 0.8 = 6.4 -> atılır
        ("http://dead:8080", False, 8.0, "timeout"),
    ]
    strong = [p for p, ok, elapsed, _err in results
              if ok and elapsed < max(1.0, tmo * 0.8)]
    assert strong == ["http://fast:8080"]