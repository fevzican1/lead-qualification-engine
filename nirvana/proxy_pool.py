"""
Ücretsiz proxy havuzu yöneticisi — Oracle ana IP'sini korur.

İş akışı (harfi harfine):
  1. Canlı ücretsiz proxy listeleri çekilir (Proxyscrape, GitHub listeleri, vb.)
  2. Her proxy HTTPS/SOCKS olarak test edilir (kısa timeout, güvenilir hedef)
  3. Yalnızca çalışan, hızlı proxy'ler .env içindeki PROXY_POOL satırına yazılır
  4. Ölmüş proxy'ler otomatik atlanır; istek asla askıya alınmaz (fail-open)
  5. .env PROXY_POOL satırı try/except ile güncellenir — proxy hatası
     sistemi asla kilitlemez

Kullanım:
    python -m nirvana.proxy_pool --refresh   # havuzu yeniler, .env'i yazar
    python -m nirvana.proxy_pool --self-test # kuru çalışma (ağ/DB yok)

Ortam değişkenleri:
    PROXY_TEST_URL        test hedefi (default: https://httpbin.org/ip)
    PROXY_TEST_TIMEOUT_S  proxy test zaman aşımı saniye (default: 8.0)
    PROXY_MAX_POOL        .env'de tutulacak maksimum çalışan proxy sayısı (default: 8)
    PROXY_FAIL_THRESHOLD  bir proxy kaç arızadan sonra atılır (default: 2)
    PROXY_FAIL_OPEN       "1" ise tüm proxy'ler ölü mü? doğrudan geç (varsayılan 1)
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

import config
from nirvana import protection

logger = logging.getLogger(__name__)

ENV_PATH = config.ROOT / ".env"

# --- Yapılandırma (ortam üzerinden override edilebilir) -----------------------

PROXY_TEST_URL = os.getenv("PROXY_TEST_URL", "https://httpbin.org/ip")
PROXY_TEST_TIMEOUT_S = float(os.getenv("PROXY_TEST_TIMEOUT_S", "8.0") or "8.0")
PROXY_MAX_POOL = int(os.getenv("PROXY_MAX_POOL", "8") or "8")
PROXY_FAIL_OPEN = os.getenv("PROXY_FAIL_OPEN", "1").strip().lower() not in {
    "0", "false", "no", "off",
}

# Güncel ücretsiz proxy kaynakları (her biri scheme:ip:port veya ip:port döner)
FREE_PROXY_SOURCES: list[str] = [
    "https://api.proxyscrape.com/v4/free-proxy-list/get"
    "?request=display_proxies&proxy_format=protocolipport&format=text",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/mertguvencli/http-proxy-list/main/proxy-list/data.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt",
]

# .env'deki PROXY_POOL satırı için kalıp
_POOL_LINE_RE = re.compile(r"^PROXY_POOL=.*$", re.M)

# Proxy başına arızalı deneme sayacı (bellek içi; işlem başlangıçta sıfırlanır)
_PROXY_FAILS: dict[str, int] = {}


# --- Proxy sağlık takibi (protection.py ile eş-zamanlı) -----------------------

def record_proxy(proxy: str, ok: bool, *, error: str = "") -> None:
    """Proxy'nin başarı/arızasını kaydeder; eşiğe ulaşanları 'ölmüş' sayar."""
    protection.record_proxy(proxy, ok, error=error)


def is_proxy_dead(proxy: str) -> bool:
    """Proxy eşikten fazla arızalıysa True (pick_proxy tarafından atılır)."""
    return protection.is_proxy_dead(proxy)


def reset_proxy(proxy: str) -> None:
    """Proxy'nin arıza sayacını sıfırlar (yeniden denenebilir hale getirir)."""
    protection.reset_proxy(proxy)


def pick_healthy_proxy() -> str | None:
    """Sağlıklı proxy döner; yoksa None (doğrudan bağlantı, $0)."""
    return protection.pick_proxy()


# --- Ücretsiz proxy kaynakları ------------------------------------------------

def _fetch_source(url: str, *, timeout: float = 15.0) -> list[str]:
    """Bir kaynaktan proxy adaylarını indirir (asla istisna fırlatmaz)."""
    try:
        r = httpx.get(url, timeout=timeout, follow_redirects=True)
        if r.status_code >= 400:
            logger.debug("proxy kaynağı %s: HTTP %d", url, r.status_code)
            return []
        text = r.text or ""
    except Exception as exc:  # noqa: BLE001 — kaynak düşerse diğerlerine devam
        logger.debug("proxy kaynağı indirilemedi %s: %s", url, str(exc)[:120])
        return []

    found: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # scheme:ip:port
        m = re.match(
            r"^(https?|socks4|socks5)://([^/\s:]+):(\d+)\s*$", line
        )
        if m:
            found.append(f"{m.group(1)}://{m.group(2)}:{m.group(3)}")
            continue
        # düz ip:port -> varsayılan http
        m = re.match(r"^([^/\s:]+):(\d+)\s*$", line)
        if m:
            found.append(f"http://{m.group(1)}:{m.group(2)}")
    return found


def fetch_free_proxies() -> list[str]:
    """Tüm kaynaklardan benzersiz proxy adaylarını toplar."""
    seen: list[str] = []
    for src in FREE_PROXY_SOURCES:
        try:
            for p in _fetch_source(src):
                if p not in seen:
                    seen.append(p)
        except Exception:  # noqa: BLE001 — tek kaynak hatası akışı durdurmaz
            logger.debug("proxy kaynak hatası %s", src, exc_info=True)
    logger.info(
        "Proxy adayı toplandı: %d adres (%d kaynak)", len(seen), len(FREE_PROXY_SOURCES)
    )
    return seen


# --- Proxy test etme ----------------------------------------------------------

def test_proxy(proxy: str, *, url: str | None = None,
               timeout: float | None = None) -> tuple[bool, float, str]:
    """Tek proxy'yi test eder: (başarılı_mi, saniye, hata_mesajı)."""
    target = url or PROXY_TEST_URL
    tmo = float(timeout if timeout is not None else PROXY_TEST_TIMEOUT_S)
    started = time.monotonic()
    try:
        proxies = {"http://": proxy, "https://": proxy}
        r = httpx.get(target, timeout=tmo, follow_redirects=True, proxies=proxies)
        elapsed = round(time.monotonic() - started, 2)
        if r.status_code < 400:
            return True, elapsed, ""
        return False, elapsed, f"http_{r.status_code}"
    except Exception as exc:  # noqa: BLE001 — zaman aşımı/bağlantı hatası = ölmüş proxy
        elapsed = round(time.monotonic() - started, 2)
        return False, elapsed, f"{type(exc).__name__}: {exc}"[:160]


def test_proxies(proxies: list[str], *,
                 url: str | None = None,
                 timeout: float | None = None) -> list[tuple[str, bool, float, str]]:
    """Birden fazla proxy'yi sırayla test eder (deterministik, tek iş parçacığı)."""
    results: list[tuple[str, bool, float, str]] = []
    for proxy in proxies:
        try:
            ok, elapsed, err = test_proxy(proxy, url=url, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — tek proxy hatası diğerlerini durdurmaz
            ok, elapsed, err = False, 0.0, f"{type(exc).__name__}: {exc}"[:160]
        results.append((proxy, ok, elapsed, err))
        status = "OK" if ok else "ÖLÜ"
        logger.info("Proxy test %s %s (%.2fs) %s", proxy, status, elapsed, err)
    return results


# --- .env güncelleme (try/except, kilitlenmez) --------------------------------

def _read_env() -> str:
    try:
        return ENV_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""


def _write_env(text: str) -> bool:
    try:
        tmp = ENV_PATH.with_suffix(".env.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(ENV_PATH)
        return True
    except OSError as exc:  # noqa: BLE001 — yazılamazsa mevcut .env korunur
        logger.warning(".env yazılamadı: %s", exc)
        return False


def update_env_proxy_pool(proxies: list[str]) -> bool:
    """
    .env içindeki PROXY_POOL satırını çalışan proxy'lerle günceller.
    Hiçbir hata sızılamaz: yazılamazsa False döner, sistem kilitlenmez.
    """
    try:
        text = _read_env()
        value = ",".join(proxies)
        if _POOL_LINE_RE.search(text):
            new_text = _POOL_LINE_RE.sub(f"PROXY_POOL={value}", text)
        else:
            new_text = text.rstrip() + f"\n# Proxy havuzu (auto-refreshed)\nPROXY_POOL={value}\n"
        if new_text == text:
            return True  # değişiklik yok
        return _write_env(new_text)
    except Exception:  # noqa: BLE001 — asla kilitlenme
        logger.exception("PROXY_POOL .env güncelleme hatası")
        return False


# --- Tam döngü ---------------------------------------------------------------

def refresh_proxy_pool(*, write_env: bool = True,
                       url: str | None = None,
                       timeout: float | None = None) -> dict[str, Any]:
    """
    Kaynakları çek -> test et -> sağkalanları .env'e yaz -> protection
    sayaçlarını sıfırla. Asla istisna fırlatmaz.
    """
    report: dict[str, Any] = {
        "ok": True,
        "fetched": 0,
        "tested": 0,
        "working": 0,
        "proxies": [],
        "env_written": False,
        "errors": [],
    }
    try:
        adaylar = fetch_free_proxies()
        report["fetched"] = len(adaylar)

        testlenen = test_proxies(adaylar, url=url, timeout=timeout)
        report["tested"] = len(testlenen)

        tmo = float(timeout if timeout is not None else PROXY_TEST_TIMEOUT_S)
        # Sadece sağlam kalanları: yanıt veren + çok yavaş olmayanlar
        strong = [
            p for p, ok, elapsed, _err in testlenen
            if ok and elapsed < max(1.0, tmo * 0.8)
        ]
        report["working"] = len(strong)

        # PROXY_POOL'a sadece sağlam olanları yaz (sınırlı sayıda)
        pool = strong[:PROXY_MAX_POOL]
        report["proxies"] = pool

        if write_env:
            if pool:
                report["env_written"] = update_env_proxy_pool(pool)
            else:
                # Hiç çalışan yoksa mevcut havuzu boşaltma (doğrudan geçiş)
                report["env_written"] = True
                logger.warning(
                    "Çalışan proxy bulunamadı; PROXY_POOL değiştirilmedi (doğrudan geçiş)"
                )

        # protection.py içi fail-sayacını sıfırla (yeni havuz temiz başlasın)
        for p in pool:
            reset_proxy(p)

    except Exception as exc:  # noqa: BLE001 — asla kilitlenme
        report["ok"] = False
        report["errors"].append(str(exc)[:200])
        logger.exception("refresh_proxy_pool hata")

    return report


def self_test() -> int:
    """Ağ yokken de çalışan kuru test."""
    record_proxy("http://test:8080", False, error="timeout")
    record_proxy("http://test:8080", False, error="timeout")
    assert is_proxy_dead("http://test:8080") is True
    record_proxy("http://test:8080", True)
    assert is_proxy_dead("http://test:8080") is False
    assert pick_healthy_proxy() is None  # boş havuz
    print("PROXY_POOL SELF-TEST OK")
    return 0


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    parser = argparse.ArgumentParser(prog="nirvana.proxy_pool")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--refresh", action="store_true",
                        help="Ücretsiz proxy listesini çek, test et ve .env PROXY_POOL'u yaz")
    parser.add_argument("--test-url", default=PROXY_TEST_URL)
    parser.add_argument("--timeout", type=float, default=PROXY_TEST_TIMEOUT_S)
    args = parser.parse_args()
    if args.self_test:
        raise SystemExit(self_test())
    if args.refresh:
        rep = refresh_proxy_pool(url=args.test_url, timeout=args.timeout)
        print("PROXY_POOL_REFRESH:", rep)
        raise SystemExit(0 if rep["ok"] else 1)
    print("Kullanım: python -m nirvana.proxy_pool --refresh [--self-test]")
    raise SystemExit(0)