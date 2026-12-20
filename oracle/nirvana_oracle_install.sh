#!/usr/bin/env bash
# Nirvana Oracle VM canlıya alma (PAYG ortamında Always-Free kaynak limitlerini koruyan kurulum).
# Tek seferlik, root ile:  sudo bash oracle/nirvana_oracle_install.sh
set -euo pipefail

APP_DIR=/opt/devsolve
UNIT_SRC="$(cd "$(dirname "$0")" && pwd)"

echo "[1/6] Uygulama dizini: $APP_DIR (tar/scp tabanlı deployment — git deposu değildir)"
cd "$APP_DIR"

echo "[1.5/6] Python venv (taze VM icin zorunlu; varsa dokunulmaz)"
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update -y >/dev/null 2>&1 || true
    apt-get install -y python3-venv python3-pip >/dev/null 2>&1 || true
  fi
  python3 -m venv "$APP_DIR/.venv"
  echo "venv olusturuldu: $APP_DIR/.venv"
fi

echo "[2/6] Python bağımlılıkları (yalnız ücretsiz paketler)"
"$APP_DIR/.venv/bin/pip" install -q -r requirements.txt
# Form hatti + webchat Playwright Chromium: DOGRU dizine kur (services
# PLAYWRIGHT_BROWSERS_PATH=$APP_DIR/.playwright bekler; aksi halde pipeline
# her turda 'executable doesn't exist' ile duser ve gunluk 100 ulasim 0 kalir).
mkdir -p "$APP_DIR/.playwright"
PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/.playwright" "$APP_DIR/.venv/bin/python" -m playwright install chromium >/dev/null 2>&1 \
  || echo "Playwright Chromium indirilemedi — pipeline sonraki turda yeniden dener"
PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/.playwright" "$APP_DIR/.venv/bin/python" -m playwright install-deps chromium >/dev/null 2>&1 || true
chmod -R a+rX "$APP_DIR/.playwright" 2>/dev/null || true

echo "[2.6/6] Dedicated CAPTCHA OCR yığını (ücretsiz apt paketleri; yoksa DOM çözücü)"
if command -v apt-get >/dev/null 2>&1; then
  (sudo -n apt-get install -y -q tesseract-ocr python3-opencv 2>/dev/null \
    || sudo apt-get install -y -q tesseract-ocr python3-opencv 2>/dev/null \
    || apt-get install -y -q tesseract-ocr python3-opencv 2>/dev/null) || echo "apt OCR kurulamadı — DOM çözücü + Pillow ile devam (maliyet $0)"
  "$APP_DIR/.venv/bin/pip" install -q pytesseract 2>/dev/null || echo "pytesseract kurulamadı — OCR'siz DOM katmanı ile devam"
else
  echo "apt yok — OCR'siz DOM katmanı ile devam"
fi
"$APP_DIR/.venv/bin/python" - <<'PY'
try:
    from nirvana import free_captcha_solver as f
    print("OCR durumu: tesseract=", f._TESSERACT_AVAILABLE, "opencv=", f._OPENCV_AVAILABLE)
except Exception as e:
    print("OCR durum okunamadı:", str(e)[:100])
PY

echo "[2.5/6] Payoneer linkini /opt/devsolve/.env içine yazma (PAYONEER_LINK verilmişse)"
if [ -n "${PAYONEER_LINK:-}" ]; then
  # sed replacement'taki & işaretini escape et (link ?t=..&src=pl içerir)
  safe="${PAYONEER_LINK//&/\\&}"
  touch "$APP_DIR/.env"
  if grep -q '^PAYONEER_PAYMENT_URL=' "$APP_DIR/.env"; then
    sed -i "s|^PAYONEER_PAYMENT_URL=.*|PAYONEER_PAYMENT_URL=${safe}|" "$APP_DIR/.env"
  else
    printf 'PAYONEER_PAYMENT_URL=%s\n' "${PAYONEER_LINK}" >> "$APP_DIR/.env"
  fi
  grep -q '^PAYMENT_CURRENCY=' "$APP_DIR/.env" || printf 'PAYMENT_CURRENCY=EUR\n' >> "$APP_DIR/.env"
  # Tutar 5000 EUR: hem yeni kurulumda yazılır hem mevcut .env güncellenir (sed).
  grep -q '^PAYMENT_AMOUNT=' "$APP_DIR/.env" && sed -i 's|^PAYMENT_AMOUNT=.*|PAYMENT_AMOUNT=5000|' "$APP_DIR/.env" || printf 'PAYMENT_AMOUNT=5000\n' >> "$APP_DIR/.env"
  echo "PAYONEER_PAYMENT_URL güncellendi."
else
  echo "PAYONEER_LINK verilmedi — .env'deki mevcut link korunuyor."
fi

echo "[3/6] Payoneer linki doğrulaması (5.000 EUR)"
"$APP_DIR/.venv/bin/python" - <<'PY'
from nirvana.payment import retainer_amount, retainer_currency, retainer_label
import config
assert retainer_amount() == 5000 and retainer_currency() == "EUR", "PAYMENT_AMOUNT/PAYMENT_CURRENCY .env'de 5000/EUR olmalı"
assert "[BURAYA_YENI_PAYONEER_LINKINI_EKLEYIN]" not in config.PAYONEER_PAYMENT_URL, "PAYONEER_PAYMENT_URL hâlâ yer tutucu"
print("OK — retainer:", retainer_label())
PY

echo "[4/6] Watchdog dry-run (kota koruması canlı test)"
"$APP_DIR/.venv/bin/python" -m nirvana.runner watchdog_quota_agent --no-notify

echo "[4.5/6] Dedicated CAPTCHA worker derleme kontrolü (max 2 worker sabiti)"
"$APP_DIR/.venv/bin/python" -m py_compile "$APP_DIR/nirvana/free_captcha_solver.py" "$APP_DIR/nirvana/free_captcha_worker.py" "$APP_DIR/nirvana/stealth_former.py"
"$APP_DIR/.venv/bin/python" - <<'PY'
from nirvana import stealth_former as sf, free_captcha_solver as fcs
assert sf.CAPTCHA_MAX_WORKERS == 2 and fcs.CAPTCHA_MAX_WORKERS == 2, "captcha worker max 2 olmali"
print("OK — captcha_queue:", sf.CAPTCHA_QUEUE_NAME, "| max_workers=2 | $0 (parali API yok)")
PY

echo "[4.6/6] Worker adaptörleri (delivery_pipeline + onboarding_worker) derleme/baglanti kontrolü"
"$APP_DIR/.venv/bin/python" -m py_compile "$APP_DIR/nirvana/delivery_worker.py" "$APP_DIR/workers/delivery_pipeline.py" "$APP_DIR/workers/onboarding_worker.py"
"$APP_DIR/.venv/bin/python" - <<'PY'
import importlib
for mod in ("workers.delivery_pipeline", "workers.onboarding_worker"):
    m = importlib.import_module(mod)
    assert callable(getattr(m, "run_batch")), mod
print("OK — workers.delivery_pipeline + workers.onboarding_worker bagli")
PY

echo "[5/6] systemd unit + timer kurulumu"
for f in nirvana-watchdog.service nirvana-watchdog.timer nirvana-supervisor.service nirvana-supervisor.timer nirvana-delivery.service nirvana-delivery.timer nirvana-deliveryworker.service nirvana-deliveryworker.timer nirvana-linkedin.service nirvana-linkedin.timer nirvana-captcha.service nirvana-captcha.timer nirvana-dispatch.service nirvana-dispatch.timer nirvana-proxy-refresh.service nirvana-proxy-refresh.timer nirvana-precision.service nirvana-precision.timer nirvana-salesbot.service nirvana-pipeline.service nirvana-fuel.service nirvana-fuel.timer nirvana-jobwatch.service nirvana-jobwatch.timer nirvana-sentinel.service nirvana-sentinel.timer nirvana-quality.service nirvana-quality.timer nirvana-autopilot.service; do
  # 217/USER kok nedeni: /etc'deki ESKI unit'te 'User=devsolve' kalmissa ve
  # VM'de o kullanici yoksa timer hic calismaz. install dosyayi ezer.
  install -m 644 "$UNIT_SRC/$f" /etc/systemd/system/
done
systemctl daemon-reload
# Eski icerikle damgalanmis failed durumu yeni icerikle de 'failed' gorunebilir;
# timer'lari temiz baslat (satis hatti bu sira durmaz: salesbot/pipeline ayri).
for u in nirvana-watchdog nirvana-delivery nirvana-deliveryworker nirvana-linkedin nirvana-captcha nirvana-dispatch nirvana-fuel nirvana-jobwatch nirvana-sentinel nirvana-quality; do
  systemctl reset-failed "$u.service" 2>/dev/null || true
done
systemctl daemon-reload

echo "[5.5/6] Dispatch hub derleme kontrolü"
"$APP_DIR/.venv/bin/python" -m py_compile "$APP_DIR/oracle/dispatch_hub.py"

echo "[5.65/6] İç yakıt motoru (local_fuel) kuru çalışma — ağ/DB yazımı YOK"
"$APP_DIR/.venv/bin/python" -m nirvana.runner local_fuel --self-test

echo "[5.66/6] İş bekçisi (job_watchdog) saf rapor — restart/bildirim YOK"
"$APP_DIR/.venv/bin/python" -m nirvana.runner job_watchdog --no-notify || true

echo "[5.67/6] Üst akıl (sentinel) karar zinciri — müdahale/yazım YOK"
"$APP_DIR/.venv/bin/python" -m nirvana.sentinel --self-test || true

echo "[5.68/6] Akıllı kalite denetimi (quality_audit) — müdahale/yazım YOK"
"$APP_DIR/.venv/bin/python" -m nirvana.quality_audit --self-test || true

echo "[5.7/6] Yerel Bot API durumu (tanımlıysa yerel, değilse bulut — fail-safe)"
"$APP_DIR/.venv/bin/python" - <<'PY'
from telegram_bot_api import status_line
print(status_line())
PY

echo "[6/6] Modülleri canlıya alma (KESİNTİSİZ devir: yeni hat önce başlar)"
# 1) FORM HATTI ÖNCE BAŞLAR — günlük 400 form kotasının taşıyıcısı.
# Kurulumla BİRLİKTE gelir; aksi halde taze bir VM'de hiçbir birim form
# göndermiyor ve günlük kota 0'da kalıyordu (canlı arıza 2026-09: gün boyu
# 0 form, kuyruk 2500).
systemctl enable nirvana-pipeline.service 2>/dev/null || true
systemctl reset-failed nirvana-pipeline.service 2>/dev/null || true
systemctl restart nirvana-pipeline.service
# 2) MUSTERI HATTI: webchat (Type=notify + WatchdogSec) + nginx reverse proxy
if [ -f "$APP_DIR/oracle/deploy_webchat.sh" ]; then
  bash "$APP_DIR/oracle/deploy_webchat.sh" || echo "::uyari::webchat deploy adimi tamamlanamadi - pipeline/salesbot etkilenmedi"
fi
# 3) Telegram sales bot (admin/operator + webchat yonlendirme)
systemctl enable nirvana-salesbot.service 2>/dev/null || true
systemctl restart nirvana-salesbot.service 2>/dev/null || true
# 4) Timer'lar (emniyet agi) + proxy havuzu yenileme
for t in nirvana-watchdog.timer nirvana-supervisor.timer nirvana-delivery.timer \
         nirvana-deliveryworker.timer nirvana-linkedin.timer nirvana-captcha.timer \
         nirvana-dispatch.timer nirvana-fuel.timer nirvana-proxy-refresh.timer \
         nirvana-precision.timer \
         nirvana-jobwatch.timer nirvana-sentinel.timer nirvana-quality.timer; do
  systemctl enable --now "$t" 2>/dev/null || true
done
# 5) tmux otopilot: sentinel + quality_audit 7/24 aktif dongu
if ! command -v tmux >/dev/null 2>&1; then
  apt-get update -y >/dev/null 2>&1 || true
  apt-get install -y tmux >/dev/null 2>&1 || true
fi
if command -v tmux >/dev/null 2>&1; then
  systemctl enable nirvana-autopilot.service 2>/dev/null || true
  systemctl restart nirvana-autopilot.service 2>/dev/null || true
  bash "$APP_DIR/oracle/tmux_autopilot.sh" up 2>/dev/null || true
else
  echo "::uyari::tmux yuklenemedi - sentinel/quality timer'lari emniyet agi olarak calisir"
fi
# 6) Ingest API + feed-sync servisleri (varsa unit)
for u in devsolve-ingest.service devsolve-feed-sync.service devsolve-feed-sync.timer; do
  if [ -f "$APP_DIR/scripts/$u" ]; then
    install -m 644 "$APP_DIR/scripts/$u" "/etc/systemd/system/$u"
  fi
done
systemctl daemon-reload
systemctl enable --now devsolve-ingest.service 2>/dev/null || true
systemctl enable --now devsolve-feed-sync.timer 2>/dev/null || true
# 7) Public HTTPS tunel (cloudflared) — OCI 80/443 kapali olsa da onay/webchat linkleri tiklanir
if [ -f "$APP_DIR/scripts/install_public_tunnel.sh" ]; then
  bash "$APP_DIR/scripts/install_public_tunnel.sh" || echo "::uyari::public tunel kurulamadi — PUBLIC_BASE_URL elle ayarlanabilir"
fi
echo "[6/6] CANLI: pipeline=$(systemctl is-active nirvana-pipeline.service 2>/dev/null || true) webchat=$(systemctl is-active nirvana-webchat.service 2>/dev/null || true) salesbot=$(systemctl is-active nirvana-salesbot.service 2>/dev/null || true) autopilot=$(systemctl is-active nirvana-autopilot.service 2>/dev/null || true)"
echo "NIRVANA ORACLE INSTALL OK"
