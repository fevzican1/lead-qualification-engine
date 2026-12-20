#!/bin/bash
# Public HTTPS tunel (cloudflared quick tunnel -> 127.0.0.1:8765).
# OCI 80/443/8765 disariya kapali olsa bile musteri/patron linkleri tiklanir.
# URL /opt/devsolve/nirvana/state/public_url.txt dosyasina yazilir; owner_email
# onay linklerini bu adres uzerinden uretir.
set -e
ARCH="amd64"
if [ "$(uname -m)" = "aarch64" ] || [ "$(uname -m)" = "arm64" ]; then ARCH="arm64"; fi
if [ ! -x /usr/local/bin/cloudflared ]; then
  curl -L --fail --retry 3 -o /usr/local/bin/cloudflared \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${ARCH}"
  chmod +x /usr/local/bin/cloudflared
fi
mkdir -p /opt/devsolve/nirvana/state
cat > /usr/local/bin/nirvana-tunnel.sh <<'EOS'
#!/bin/bash
LOG=/tmp/cloudflared.log
STATE=/opt/devsolve/nirvana/state/public_url.txt
while true; do
  : > "$LOG"
  /usr/local/bin/cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8765 > "$LOG" 2>&1 &
  PID=$!
  for i in $(seq 1 45); do
    URL=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG" 2>/dev/null | tail -1)
    if [ -n "$URL" ]; then
      echo "$URL" > "$STATE"
      chmod 644 "$STATE"
      echo "tunnel up: $URL"
      break
    fi
    sleep 1
  done
  wait $PID
  sleep 3
done
EOS
chmod +x /usr/local/bin/nirvana-tunnel.sh
cat > /etc/systemd/system/nirvana-tunnel.service <<'EOS'
[Unit]
Description=Nirvana public HTTPS tunnel (cloudflared quick tunnel -> webchat 8765)
After=network-online.target nirvana-webchat.service
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/nirvana-tunnel.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOS
systemctl daemon-reload
systemctl enable nirvana-tunnel.service
systemctl restart nirvana-tunnel.service
sleep 12
cat /opt/devsolve/nirvana/state/public_url.txt 2>/dev/null || echo "tunnel URL henuz hazir degil"
