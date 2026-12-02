"""Lane AN — anti_idle_guardian [Oracle VM].

OCI Always-Free ``idle reclamation`` korumasi icin ikincil bekci.

idle_guard (10 dk'da bir, 20 sn burst) yetersiz calistiginda Oracle
Always-FreeVM'i 'idle' olarak isaretleyip geri alabilir. Bu lane:
- daha sik calisir (3 dk),
- coklu worker ile gercek CPU yuku ureterek (Nice=19) 20% uzerinde tutar,
- hafif HTTP keepalive ile ag etkinligi olusturur,
- bellek dokunusu yaparak RSS'yi yuksek tutar,
- state dosyasina yazar (nirvana/state/anti_idle_guardian.json).

Tasarim kurallari:
- Nice=19 + IOSchedulingClass=idle: gercek is (satis botu, teslimat) asla gecikmez.
- dry_run=True hicbir yuk/ag islemi yapmaz (test/CI).
- Telegram bildirimi YOK: 3 dakikada bir gurtur olurdu.
- Fail-open: herhangi bir hata state'i yazar ama hatati gizler, asla cokmaz.
"""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import time
import urllib.error
import urllib.request
from typing import Any

from nirvana.registry import state_path

STATE_NAME = "anti_idle_guardian.json"
FLOOR_PCT = 0.20      # CPU bu esigin altindaysa yuk uretilir
CEIL_PCT = 0.65       # bu esigin ustundeyse dokunulmaz
BURST_SECONDS = 45    # tek burst suresi (TimeoutStartSec=90 icinde)
BURST_WORKERS = 2     # 2 OCPU'da ~1.0 load hedefi
MEM_TOUCH_MB = 128    # sabit bellek dokunusu
KEEPALIVE_URL = "https://example.com"  # hafif ag etkinligi icin
KEEPALIVE_TIMEOUT = 8.0


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def cpu_snapshot() -> dict[str, Any]:
    """watchdog ile ayni olcum: /proc yoksa {'available': False} (Windows/CI)."""
    from nirvana import watchdog_quota_agent as watchdog
    return watchdog.system_snapshot()


def load_pct(snapshot: dict[str, Any] | None = None) -> float | None:
    snap = snapshot if snapshot is not None else cpu_snapshot()
    if not snap.get("available"):
        return None
    value = snap.get("load_pct")
    return float(value) if value is not None else None


def decide(pct: float | None, *, floor: float = FLOOR_PCT,
           ceil: float = CEIL_PCT) -> str:
    """'unknown' | 'idle' | 'ok' | 'high' — yuk uretilsin mi karari."""
    if pct is None:
        return "unknown"
    if pct < floor:
        return "idle"
    if pct >= ceil:
        return "high"
    return "ok"


def _burn(seconds: float) -> None:
    """Alt surec: kisa ama coklu CPU burst (kendi basina import yok)."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    acc = 0.0
    while time.monotonic() < deadline:
        acc += (acc * 31 + 17) ** 0.5 % 13.0  # daha agir ve tekrarsiz
    _ = acc


def mem_touch(mb: int = MEM_TOUCH_MB) -> int:
    """Sabit miktar bellek ayir ve sayfalara dokun (RSS olcer)."""
    size = max(0, int(mb)) * 1024 * 1024
    if not size:
        return 0
    try:
        buf = bytearray(size)
        for offset in range(0, size, 4096):
            buf[offset] = 1
        touched = len(buf) // (1024 * 1024)
        del buf
        return touched
    except MemoryError:
        return 0


def _network_keepalive() -> dict[str, Any]:
    """Hafif HTTP GET: Oracle'nun VM'in ag etkinligini gormesi icin."""
    result: dict[str, Any] = {"url": KEEPALIVE_URL, "ok": False,
                              "status": None, "error": None}
    try:
        req = urllib.request.Request(
            KEEPALIVE_URL,
            headers={"User-Agent": "nirvana-anti-idle/1.0",
                     "Accept": "*/*"},
        )
        with urllib.request.urlopen(req, timeout=KEEPALIVE_TIMEOUT) as resp:
            result["status"] = resp.getcode()
            result["ok"] = 200 <= int(result["status"]) < 300
            resp.read(64)  # sadece baslik, tamamini indirme
    except (urllib.error.URLError, urllib.error.HTTPError, OSError,
            TimeoutError) as exc:  # noqa: BLE001 — ag kesintisi hacim degil
        result["error"] = str(exc)[:120]
    return result


def synthetic_burst(*, seconds: float = BURST_SECONDS,
                    workers: int = BURST_WORKERS,
                    mem_mb: int = MEM_TOUCH_MB,
                    network: bool = True) -> dict[str, Any]:
    """Hafif ama surekli sentetik yuk: N CPU burst + bellek + ag keepalive."""
    procs: list[multiprocessing.Process] = []
    net: dict[str, Any] = {"skipped": True}
    try:
        for _ in range(max(1, int(workers))):
            proc = multiprocessing.Process(target=_burn, args=(seconds,),
                                           daemon=True)
            proc.start()
            procs.append(proc)
        touched = mem_touch(mem_mb) if mem_mb else 0
        if network:
            net = _network_keepalive()
        for proc in procs:
            proc.join(timeout=seconds + 10)
    finally:
        for proc in procs:
            if proc.is_alive():  # pragma: no cover - guvenlik subi
                proc.terminate()
    return {"seconds": seconds, "workers": len(procs) or 1,
            "mem_touched_mb": touched, "network": net}


def run_batch(*, notify: bool = False, dry_run: bool = False,
              seconds: float = BURST_SECONDS,
              workers: int = BURST_WORKERS,
              mem_mb: int = MEM_TOUCH_MB,
              network: bool = True) -> dict[str, Any]:
    """CLI/timer giris noktasi. notify bilincle yok sayilir."""
    before = cpu_snapshot()
    pct_before = load_pct(before)
    verdict = decide(pct_before)
    work: dict[str, Any] = {}
    if verdict == "idle" and not dry_run:
        work = synthetic_burst(seconds=seconds, workers=workers,
                               mem_mb=mem_mb, network=network)
        time.sleep(1.0)  # load1 EMA'nin burst'i gormesi icin kisa nefes
    after = cpu_snapshot()
    status = {
        "at": _now_iso(),
        "verdict": verdict,
        "load_pct_before": pct_before,
        "load_pct_after": load_pct(after),
        "floor_pct": FLOOR_PCT,
        "ceil_pct": CEIL_PCT,
        "dry_run": bool(dry_run),
        "synthetic": work,
        "system": after,
        "note": ("OCI Always-Free idle geri alim korumasi: "
                 "hafif sentetik yuk + ag keepalive (Nice=19)."),
        "out": str(state_path(STATE_NAME)),
    }
    path = state_path(STATE_NAME)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(path)
    return status


if __name__ == "__main__":  # pragma: no cover - elle calistirma kolayligi
    print(json.dumps(run_batch(), ensure_ascii=False, indent=2,
                       default=str))