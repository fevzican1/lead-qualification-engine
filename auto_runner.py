"""
Continuous loop: refill the lead queue, then qualify and submit.

Each cycle:
  1. reload B2B/Oracle knowledge
  2. ingest Common Crawl feed (zero Oracle HTTP)
  3. catalog dump into the queue (zero HTTP) until QUEUE_MAX
  4. HTTP discovery only if fuel is thin AND probe budget remains
  5. pipeline.py --submit (Chromium slice, daily/hourly form caps)
  6. sleep 90s while the hour is open — HTTP empty does not park the loop.
     Sleep until next UTC hour only on hourly form cap; until midnight on daily form cap.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import config
import domain_store
import feed_ingest
import heartbeat
import knowledge
import lead_discovery
import owner_notify
import task_queue

logger = logging.getLogger(__name__)
PYTHON = Path(sys.executable)


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if sys.platform == "win32":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=15)
    except Exception:
        pass


def _run(script: str, extra: list[str] | None = None, *, timeout: int | None = None) -> int:
    args = [str(PYTHON), str(config.ROOT / script)]
    if extra:
        args.extend(extra)
    logger.info("Running: %s", " ".join(args))
    env = os.environ.copy()
    env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(config.ROOT / ".playwright"))
    # systemd WatchdogSec kesmesini onle: ALT SUREC kosarken de WATCHDOG=1 gonder.
    # Canli ariza (2026-09-29): 1 saati asan pipeline kosusu watchdog tarafindan
    # SIGABRT ile kesiliyor, tur yarida kaliyor ve gunluk 400 hedefi dusuyordu.
    stop = threading.Event()

    def _pulse_loop() -> None:
        while not stop.wait(30.0):
            try:
                heartbeat.pulse("auto_runner")
            except Exception:  # noqa: BLE001
                pass

    pulse_thread = threading.Thread(target=_pulse_loop, daemon=True)
    pulse_thread.start()
    try:
        if timeout:
            proc = subprocess.Popen(
                args,
                cwd=str(config.ROOT),
                env=env,
                start_new_session=True,
            )
            try:
                return int(proc.wait(timeout=timeout))
            except subprocess.TimeoutExpired:
                logger.error("%s exceeded %ss — killed hung Chromium", script, timeout)
                _kill_tree(proc)
                return 124
        completed = subprocess.run(
            args,
            cwd=str(config.ROOT),
            env=env,
            check=False,
        )
        return int(completed.returncode)
    except Exception:
        logger.exception("Failed to launch %s", script)
        return 1
    finally:
        stop.set()
        try:
            heartbeat.pulse("auto_runner")
        except Exception:  # noqa: BLE001
            pass


_starve_pinged_hour: list[str] = []

# ÇİFT MOTOR: arka plan CAPTCHA kuyruğu soğuması (systemd timer ile çakışmasın).
_CAPTCHA_KICK_TS: list[float] = [0.0]
CAPTCHA_KICK_MIN_GAP_S = 600.0

# İÇ YAKIT: yerel keşif (Tranco/CDX/tohum) arka planda ateşlenir; ana hat beklemez.
_LOCAL_FUEL_KICK_TS: list[float] = [0.0]
LOCAL_FUEL_KICK_MIN_GAP_S = float(os.getenv("LOCAL_FUEL_KICK_MIN_GAP_S", "1800") or 1800)


def _kick_local_fuel(reason: str = "") -> None:
    """Yakıt kıtlığında iç kaynaklı beslemeyi ARKA PLANDA ateşle (sıfır bekleme).

    ``hot_fuel`` rezervuarı hedefin altındaysa yerel keşif (Tranco dilimi +
    Common Crawl CDX + yerel tohum listesi) ayrı süreçte çalışır; ana hat yalnızca
    anında döner. Böylece dış feed (GitHub/CDN) gecikse bile yakıt üretimi
    Oracle VM'in içinde devam eder ve günlük 400+ kapasite boş kalmaz.
    """
    if not bool(getattr(config, "LOCAL_FUEL_ENABLED", True)):
        return
    try:
        from nirvana import local_fuel

        if not local_fuel.enabled():
            return
    except Exception:  # noqa: BLE001 — modül yoksa sessiz geç (fail-open)
        return
    now = time.time()
    if now - _LOCAL_FUEL_KICK_TS[0] < LOCAL_FUEL_KICK_MIN_GAP_S:
        return
    _LOCAL_FUEL_KICK_TS[0] = now
    try:
        subprocess.Popen(
            [str(PYTHON), "-m", "nirvana.runner", "local_fuel"],
            cwd=str(config.ROOT),
            env=os.environ.copy(),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print(f"İÇ YAKIT: arka plan yerel keşif atıldı {reason}".rstrip())
    except Exception:
        logger.exception("local fuel kick failed — main loop unaffected")


def _feed_hot_fuel() -> None:
    """Yakıt kıtlığının önlenmesi: hot_fuel.db -> domain kuyruğu (sıfır HTTP).

    import_targets.py ile dışarıdan beslenen havuzu her turda ana kuyruğa
    aktarır; ağ senkronu YOK (local feed dosyaları + SQLite okuma/yazma).
    Havuz hedefin altına düşerse İÇ besleme (local_fuel) arka planda tetiklenir:
    dış bağımlılık (GitHub/CDN) olmadan da yakıt üretilir.
    """
    try:
        from nirvana import hot_fuel

        hf = hot_fuel.refill(allow_network=False)
        primed = hot_fuel.prime_queue(limit=200)
        if primed:
            print(
                f"Hot-fuel ikmal: +{primed} hedef kuyruğa alındı "
                f"(havuz hazır {hf.get('ready', 0)}/{hf.get('target', 0)})"
            )
        ready = int(hf.get("ready") or 0)
        want = int(hf.get("target") or 0)
        if want and ready < want:
            _kick_local_fuel(f"(havuz {ready}/{want})")
    except Exception:
        logger.exception("hot fuel feed failed — pipeline unaffected")


def _kick_captcha_worker() -> None:
    """ÇİFT MOTOR: kuyrukta CAPTCHA varsa arka plan motoru anında ateşlenir.

    Popen beklemeden döner — ana hat asla captcha_queue tüketimini beklemez
    (kilitlenme/atlama YOK; lead kaybı sıfır). Timer ile çakışmasın diye
    10 dakika soğuma uygulanır; kuyruk boşsa hiç dokunulmaz.
    """
    try:
        from nirvana.stealth_former import captcha_queue_depth

        queued = int(captcha_queue_depth().get("queued") or 0)
        if queued <= 0:
            return
        now = time.time()
        if now - _CAPTCHA_KICK_TS[0] < CAPTCHA_KICK_MIN_GAP_S:
            return
        _CAPTCHA_KICK_TS[0] = now
        subprocess.Popen(
            [str(PYTHON), "-m", "nirvana.runner", "free_captcha_worker"],
            cwd=str(config.ROOT),
            env=os.environ.copy(),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print(f"ÇİFT MOTOR: arka plan CAPTCHA kuyruğu atıldı (bekleyen: {queued})")
    except Exception:
        logger.exception("captcha worker kick failed — main loop unaffected")


def _hourly_floor() -> int:
    floor = int(getattr(config, "HOURLY_SUBMIT_FLOOR", 30) or 30)
    return min(floor, int(knowledge.hourly_cap()))


def _fuel_target() -> int:
    return domain_store.chromium_fuel_target()


def _warn_if_starving(*, feed_updated_at: str = "") -> None:
    """Tell the owner when fuel is too thin for the hourly floor — after feed sync."""
    _today_n, hour_n = knowledge.submit_counts()
    need = max(0, _hourly_floor() - hour_n)
    if need <= 0:
        return
    fuel = domain_store.chromium_fuel_count()
    # Roughly a third of visits are CAPTCHA / no-form, so budget 3 hosts per post.
    if fuel >= need * 3:
        return
    stamp = time.strftime("%Y-%m-%dT%H", time.gmtime())
    if stamp in _starve_pinged_hour:
        return
    _starve_pinged_hour.append(stamp)
    del _starve_pinged_hour[:-6]
    feed_line = f"GitHub feed: {feed_updated_at or 'bilinmiyor'}\n" if feed_updated_at else ""
    msg = (
        "Yakıt düşük — saatlik taban riski.\n"
        f"Bu saat form: {hour_n}/{knowledge.hourly_cap()} (taban {_hourly_floor()})\n"
        f"Chromium yakıtı: {fuel} host (gereken ~{need * 3})\n"
        f"Kuyruk: {domain_store.queue_depth()}\n"
        f"{feed_line}"
        "Oracle her tur GitHub feed çeker; yeni host yoksa GitHub harvest beklenir.\n"
        "(Harvest Oracle'da değil — GitHub Actions'ta çalışır.)"
    )
    logger.warning("Queue starving: fuel=%s need=%s", fuel, need * 3)
    owner_notify.send(msg)


def _sleep_after_cycle() -> int:
    if not getattr(config, "SMB_LANE_ENABLED", False):
        # Discovery runs every six hours; do not download its feed every 20s.
        return 900
    today_n, hour_n = knowledge.submit_counts()
    daily = knowledge.daily_cap()
    hourly = knowledge.hourly_cap()
    fuel = domain_store.chromium_fuel_count()
    if today_n >= daily:
        wait = min(knowledge.seconds_until_utc_midnight(), max(config.AUTO_RUNNER_SLEEP_SECONDS, 3600))
        logger.info("Daily cap %s/%s — sleeping %ss until a new UTC day", today_n, daily, wait)
        return wait
    if hour_n >= hourly:
        # Rolling window: wait only until the oldest submit ages out, then resume.
        wait = min(300, knowledge.seconds_until_hour_slot())
        logger.info("Hourly cap %s/%s — slot opens in ~%ss", hour_n, hourly, wait)
        return wait
    target = _fuel_target()
    # HTTP empty does not park the machine. Fill the hour toward the floor first.
    if fuel < target and hour_n < _hourly_floor():
        wait = 20
    elif hour_n < _hourly_floor() and fuel > 0:
        wait = 20
    elif hour_n < hourly:
        wait = 25
    else:
        wait = 60
    logger.info(
        "Hour open %s/%s fuel=%s queue=%s http=%s — next cycle in %ss",
        hour_n,
        hourly,
        fuel,
        domain_store.queue_depth(),
        domain_store.http_budget_label(),
        wait,
    )
    return wait


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    os.chdir(config.ROOT)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    print("--- TAM OTONOM SATIS MOTORU BASLATILDI ---")
    # systemd Type=notify: READY=1 hemen gönderilir (boot gecikmesi yok).
    # Her turda WATCHDOG=1 gider; döngü gerçekten kilitlenirse systemd süreci
    # temiz bellekle yeniden başlatır — bu, hattı askıya almadan kendini
    # onarmanın en temiz yolu (elle kill yok, harici bekçi yok).
    heartbeat.ready()
    cycle = 0
    # KALP ATISI: inline ag/is bloklari (feed senkronu, ingest, heal, kurumsal
    # basvuru) SUBPROCESS DEGIL; nabiz sadece cycle_start/end ve _run alt-surecte
    # atiliyordu. Uzun bir GitHub feed senkronu SUPERVISOR_PIPELINE_MAX_AGE_S(180s)
    # degerini asinca DIS NOBETCI nabizi "olu" sayip kill -9 + restart atiyor;
    # auto_runner her seferinde "Tur 1"den baslayip [3/3] submit asamasina HIC
    # ulasamiyor (canli ariza: gunlerce 0 form + kesinti bildirimi spami). Bu
    # bagimsiz thread TUM inline bloklar boyunca nabiz atar; boylece artik
    # yalnizca GERCEK donma (thread de bloklanirsa) oldurulur — yanlis kill YOK,
    # submit hatti KIRILMAZ, gunduz/gece 0-gonderim takilmasi ortadan kalkar.
    _hb_stop = threading.Event()

    def _heartbeat_daemon() -> None:
        while not _hb_stop.wait(25.0):
            try:
                heartbeat.pulse("auto_runner", {"cycle": cycle, "phase": "alive"})
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_heartbeat_daemon, name="auto-runner-heartbeat", daemon=True).start()
    while True:
        cycle += 1
        print(f"\n=== Tur {cycle} ===")
        heartbeat.pulse("auto_runner", {"cycle": cycle, "phase": "cycle_start"})
        try:
            relay = task_queue.run_due(
                "telegram_notify", owner_notify.deliver_queued_notify, limit=10,
            )
            if relay.get("done"):
                print(f"Kuyruktaki bildirim iletildi: {relay}")
        except Exception:
            logger.exception("Queued notify relay failed (auto_runner)")
        # Patron onayı artık YALNIZCA imzalı web linkinden (webchat /owner/approval
        # ve /owner/refund) alınır. IMAP gelen-kutusu okuması KALDIRILDI — owner
        # ana Gmail hesabına okuma/silme izni vermek istemiyor (SMTP App Password
        # yalnızca GÖNDERİM için kullanılır).
        knowledge.reload_overlays()
        knowledge.refresh()
        domain_store.hydrate_from_leads()
        pruned = domain_store.prune_dead_queue()
        if pruned:
            print(f"Ölü kuyruk budandı: {pruned} CAPTCHA/formsuz host düştü")
        giants = domain_store.prune_enterprise_queue()
        if giants:
            print(f"Dev perakende kuyruktan çıktı: {giants}")
        junk = domain_store.prune_noise_queue()
        if junk:
            print(f"Demo/hash Shopify kuyruktan çıktı: {junk}")
        unverified = domain_store.purge_unverified_queue()
        if unverified:
            print(f"Form doğrulanmamış {unverified} feed satırı kuyruktan düştü")
        reclaimed = domain_store.reclaim_false_kills()
        if reclaimed:
            print(f"Yanlış ölü işaretlenen {reclaimed} domain geri alındı")
        clamped = domain_store.clamp_long_defers()
        if clamped:
            print(f"{clamped} uzun erteleme kısaltıldı (max {int(getattr(config, 'DEFER_MINUTES', 20) or 20)} dk)")

        target = int(getattr(config, "QUEUE_TARGET", 150) or 150)
        cap = int(getattr(config, "QUEUE_MAX", 250) or 250)
        min_easy = int(getattr(config, "EASY_SCORE_MIN", 55) or 55)
        dumped = domain_store.evict_below(min_easy)
        if dumped:
            print(f"Düşük skorlu kuyruk atıldı: {dumped} (HTTP yok, yer açıldı)")
        tr_purged = domain_store.purge_turkey()
        if tr_purged:
            print(f"OUTREACH TR HARIC: {tr_purged} .tr domain kuyruktan çıkarıldı")

        smb_early = bool(getattr(config, "SMB_LANE_ENABLED", False))
        print("\n[0/3] Dış feed (Common Crawl / GitHub, Oracle HTTP yok)...")
        feed_stamp = ""
        if smb_early:
            try:
                import target_pool

                pool_stats = target_pool.sync()
                if pool_stats["approved"] or pool_stats["promoted"]:
                    print(
                        f"Target pool auto-approve approved={pool_stats['approved']} "
                        f"promoted={pool_stats['promoted']}"
                    )
                fuel_now = domain_store.chromium_fuel_count()
                fuel_target = domain_store.chromium_fuel_target()
                force_low = (
                    domain_store.queue_depth()
                    < int(getattr(config, "QUEUE_REFILL_BELOW", 80) or 80)
                    or fuel_now < fuel_target
                )
                # The 5-minute devsolve-feed-sync timer already refreshes the feed;
                # the runner re-syncs inline only when the tank is thin or every
                # 3rd cycle so Chromium gets the lion's share of each cycle.
                synced = None
                if force_low or cycle % 3 == 1:
                    synced = feed_ingest.sync_github_feed()
                feed_stamp = str((synced or {}).get("updated_at") or "")
                if synced:
                    print(f"GitHub feed senkron: {synced.get('count', 0)} host, updated={feed_stamp or '?'}")
                fed = feed_ingest.ingest(force_low=force_low)
                if domain_store.chromium_fuel_count() < fuel_target:
                    # Tank still thin after one pass — pull the freshest feed and burst again.
                    synced2 = feed_ingest.sync_github_feed()
                    if synced2:
                        feed_stamp = str(synced2.get("updated_at") or feed_stamp)
                        fed += feed_ingest.ingest(force_low=True)
                print(f"Feed +{fed} | kuyruk={domain_store.queue_depth()}/{cap} | fuel={domain_store.chromium_fuel_count()}")
            except Exception:
                logger.exception("Feed ingest failed — catalog/heal still run")
        else:
            print("SMB feed atlandı (şerit kapalı) — kurumsal feed [FAZ-C] bloğunda çekilir.")

        if smb_early:
            _warn_if_starving(feed_updated_at=feed_stamp)

        smb = bool(getattr(config, "SMB_LANE_ENABLED", False))
        # Yakıt kıtlığının önlenmesi: import_targets ile gelen hot_fuel.db
        # havuzunu ana kuyruğa aktar (sıfır HTTP, ana akışı kilitlemez).
        _feed_hot_fuel()
        pipeline_code = 0
        if smb:
            print("\n[1/3] Katalog kuyruğa basılıyor (HTTP yok, kota yanmaz)...")
            finder_code = _run("lead_finder.py")
            if finder_code != 0:
                logger.warning("lead_finder exited %s", finder_code)
            print(f"Kuyruk={domain_store.queue_depth()}/{cap} (hedef {target})")

            print("\n[2/3] Keşif (hazır nitelikli kuyruk inceyse, 1x HEAD)...")
            http_left = domain_store.http_budget_remaining(role="discovery")
            ready = domain_store.ready_pool_size()
            fuel80 = domain_store.chromium_fuel_count(min_easy=int(getattr(config, "FEED_MIN_SCORE", 80) or 80))
            fuel = domain_store.chromium_fuel_count()
            print(
                f"Hazır nitelikli={ready} | fuel80={fuel80} | chromium_fuel={fuel} | "
                f"kuyruk={domain_store.queue_depth()}/{cap}"
            )
            fuel_target = _fuel_target()
            needs_fuel = fuel < fuel_target or fuel80 < fuel_target
            topup = 0
            if not needs_fuel and http_left >= 4:
                _t, hour_now = knowledge.submit_counts()
                if hour_now < _hourly_floor():
                    topup = 2
            if http_left >= 2 and (needs_fuel or topup):
                try:
                    added = lead_discovery.heal_queue(topup=topup)
                    print(
                        f"Self-heal +{added} | hazır={domain_store.ready_pool_size()} "
                        f"| fuel={domain_store.chromium_fuel_count()}/{fuel_target} "
                        f"| http={domain_store.http_budget_label()}"
                    )
                except Exception:
                    logger.exception("Heal failed — pipeline still runs")
            else:
                why = (
                    "http saatlik/günlük tavan"
                    if http_left < 2
                    else f"fuel yeterli (>={fuel_target}), saat tabanda değil — keşif ertelendi"
                )
                print(
                    f"Discovery atlandı ({why}; hazır={ready}, fuel={fuel}/{fuel_target}, "
                    f"kuyruk={domain_store.queue_depth()}/{cap}, "
                    f"http={domain_store.http_budget_label()})"
                )
        else:
            # Faz C: SMB müşteri-bulma şeridi kapalı. Keşif GitHub'da (Actions
            # enterprise harvest) yapılır; Oracle yalnızca feed dosyasını çeker.
            print(
                "\n[FAZ-C] SMB şeridi kapalı — kurumsal contractor kanalı birincil "
                f"(kuyruk={domain_store.queue_depth()}/{cap}, http={domain_store.http_budget_label()})"
            )
            try:
                ent_sync = feed_ingest.sync_enterprise_feed()
                if ent_sync:
                    print(
                        f"Kurumsal feed: {ent_sync['count']} hedef, "
                        f"updated={ent_sync['updated_at'] or '?'}"
                    )
                else:
                    print("Kurumsal feed: değişiklik yok / yapılandırılmadı")
            except Exception:
                logger.exception("Enterprise feed sync failed — only a still-fresh verified feed may be used")

        if not knowledge.oracle_safe():
            logger.warning("Oracle RAM tight — skip Chromium this hour")
            owner_notify.send("RAM sıkışık — bu tur Chromium atlandı, 1 saat sonra tekrar.")
            time.sleep(3600)
            continue

        if smb and not getattr(config, "FORM_LANE_ON_GITHUB", False):
            print("\n[3/3] Formlar dolduruluyor...")
            # Her sayfa işleminin kendi Playwright timeout'u var; ANCAK turun
            # tamamı da sınırlı olmalı: takılı bir Chromium/POST, timeout yokken
            # form hattını saatlerce kilitliyordu (canlı arıza 2026-09: son log
            # 18:20'de kalıp gün boyu 0 form gönderildi). Sınır dolunca süreç
            # ağacı öldürülür, tur kapanır ve bir sonraki tur temiz başlar.
            pipeline_code = _run(
                "pipeline.py",
                ["--targets", str(config.TARGETS_PATH), "--submit"],
                timeout=int(getattr(config, "PIPELINE_RUN_TIMEOUT_SECONDS", 2400) or 2400),
            )
            # Tur içi nabız: uzun Chromium turu boyunca systemd watchdog'u
            # beslensin (WatchdogSec tur süresinden büyük; yine de taze tutar).
            heartbeat.pulse("auto_runner", {"cycle": cycle, "phase": "after_pipeline",
                                            "exit_code": pipeline_code})
            if pipeline_code == 124:
                logger.error(
                    "pipeline turu %ss sınırında kesildi — takılı Chromium öldürüldü",
                    getattr(config, "PIPELINE_RUN_TIMEOUT_SECONDS", 600),
                )
                # Lane AX: hata sınıflandırıcı — GEÇİCİ arızada KESİNTİ mesajı YOK
                # (sentinel/job_watchdog/systemd sessizce onarır, manifest TRUE).
                # MANTIKSAL kırılmada nokta atışı Telegram + manifest FALSE + dur.
                today_n, hour_n = knowledge.submit_counts()
                try:
                    from nirvana import error_classifier as _ec
                    _verdict = _ec.classify(
                        "pipeline turu %ss duvar-saatinde kesildi; takili Chromium "
                        "kill -9 ile olduruldu" % int(getattr(
                            config, "PIPELINE_RUN_TIMEOUT_SECONDS", 600) or 600),
                        exit_code=124)
                except Exception:
                    _verdict = {"kind": "transient", "reason": "siniflandirici yok",
                                "sig": "", "count": 1, "notify_now": False}
                if _verdict.get("kind") == "logic" and _verdict.get("notify_now"):
                    try:
                        from nirvana import manifest_state as _ms
                        _ms.set_false(
                            "pipeline",
                            "duvar-saati kill surekli tekrarliyor (x%s): %s"
                            % (_verdict.get("count"), _verdict.get("reason")))
                    except Exception:
                        pass
                    owner_notify.send(
                        f"KESINTI (nokta atisi): pipeline turu duvar-saati sinirinda "
                        f"{_verdict.get('count')}x takildi — self-heal cozemedi, KOD/MANTIK suphesi. "
                        f"Olculen: saat {hour_n}/{knowledge.hourly_cap()} | gun {today_n}/{knowledge.daily_cap()} | "
                        f"kuyruk={domain_store.queue_depth()}/{cap}. Manifest FALSE cekildi; duzeltme bekleniyor.",
                        high_priority=True,
                    )
                else:
                    logger.info("Gecici tur kesintisi (x%s) — self-heal devrede, KESINTI mesaji atilmadi",
                                _verdict.get("count"))
            elif pipeline_code != 0:
                logger.warning("pipeline exited %s — will retry next cycle", pipeline_code)
                today_n, hour_n = knowledge.submit_counts()
                try:
                    from nirvana import error_classifier as _ec2
                    _v2 = _ec2.classify("pipeline turu hata ile bitti kod %s" % pipeline_code,
                                        exit_code=int(pipeline_code))
                except Exception:
                    _v2 = {"kind": "transient", "reason": "siniflandirici yok",
                           "sig": "", "count": 1, "notify_now": False}
                if _v2.get("kind") == "logic" and _v2.get("notify_now"):
                    try:
                        from nirvana import manifest_state as _ms2
                        _ms2.set_false("pipeline", "pipeline kod %s ile kirildi: %s"
                                       % (pipeline_code, _v2.get("reason")))
                    except Exception:
                        pass
                    owner_notify.send(
                        f"KESINTI (nokta atisi): pipeline kod {pipeline_code} ile kirildi "
                        f"(x{_v2.get('count')}). Olculen: saat {hour_n}/{knowledge.hourly_cap()} | "
                        f"gun {today_n}/{knowledge.daily_cap()} | kuyruk={domain_store.queue_depth()}/{cap}. "
                        f"Manifest FALSE cekildi; duzeltme bekleniyor.",
                        high_priority=True,
                    )
                else:
                    logger.info("Gecici pipeline hatasi kod %s (x%s) — self-heal devrede",
                                pipeline_code, _v2.get("count"))

        # Faz A — kurumsal contractor başvuru kanalı. Aynı Oracle kotasını
        # paylaşır: sub-cap'li (gün 4 / saat 2), kota daralırsa pipeline önce.
        try:
            import enterprise_apply

            ent = enterprise_apply.run_batch()
            if ent.get("ran"):
                print(
                    f"[FAZ-A] Kurumsal başvuru: {ent.get('applied', 0)} onaylı, "
                    f"{ent.get('skipped', 0)} atlandı"
                )
            else:
                print(f"[FAZ-A] Atlandı: {ent.get('why', '?')}")
        except Exception:
            logger.exception("Enterprise apply failed — pipeline unaffected")

        # ÇİFT MOTOR: CAPTCHA/WAF kuyruğu ana hattı beklemeden arka planda
        # tüketilir (fire-and-forget; ana hat asla kuyruk process'ini beklemez).
        _kick_captcha_worker()

        wait = _sleep_after_cycle()
        heartbeat.pulse("auto_runner", {"cycle": cycle, "phase": "cycle_end",
                                        "wait_s": wait})
        print(f"\n[BILGI] Tur {cycle} tamamlandı. kuyruk={domain_store.queue_depth()}/{cap}. {wait}s sonra yeni tur...")
        today_n, hour_n = knowledge.submit_counts()
        if wait >= 300 or pipeline_code != 0 or today_n >= knowledge.daily_cap() or hour_n >= knowledge.hourly_cap():
            owner_notify.send(
                f"Tur {cycle} kapandı. Kuyruk={domain_store.queue_depth()}/{cap}. "
                f"Form saat {hour_n}/{knowledge.hourly_cap()} gün {today_n}/{knowledge.daily_cap()}. "
                f"{max(1, wait // 60)} dk sonra yeni tur."
            )
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nAuto runner stopped.")
        sys.exit(130)
