#!/usr/bin/env bash
# DevSolve stack deployment (Oracle ARM VM, 1:1 NAT).
# Generates strong secrets, writes the compose-level .env + SearXNG config,
# then starts the whole customer-funnel stack idempotently.
#
# Precondition: the matching docker-compose.stack.yml sits in this directory.
# Usage (on the server):  sudo bash oracle/stack/deploy_stack.sh
set -euo pipefail

# --- Pre-requisites (idempotent, first-run friendly) ---
if ! command -v docker >/dev/null 2>&1; then
  echo "==> Docker kuruluyor (get.docker.com)"
  curl -fsSL https://get.docker.com -o /tmp/get-docker.sh
  sh /tmp/get-docker.sh
fi
systemctl enable --now docker >/dev/null 2>&1 || true

STACK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE="$STACK_DIR/docker-compose.stack.yml"

if [ ! -f "$COMPOSE" ]; then
  echo "compose file not found: $COMPOSE" >&2
  exit 1
fi

mkdir -p "$STACK_DIR/searxng"

gen() { openssl rand -hex "$1"; }

DOCUMENSO_DB_PASSWORD=$(gen 24)
DOCUMENSO_NEXTAUTH_SECRET=$(gen 32)
DOCUMENSO_SECRET=$(gen 32)
DOCUMENSO_ENCRYPTION_KEY=$(gen 32)
DOCUMENSO_ENCRYPTION_SECONDARY_KEY=$(gen 32)
SEARXNG_SECRET=$(gen 32)

# Idempotent: only regenerate if the file is missing or still carries the placeholder.
if [ ! -f "$STACK_DIR/.env" ] || grep -q 'degistir' "$STACK_DIR/.env" 2>/dev/null; then
  cat > "$STACK_DIR/.env" <<ENV
DOCUMENSO_DB_PASSWORD=$DOCUMENSO_DB_PASSWORD
DOCUMENSO_NEXTAUTH_SECRET=$DOCUMENSO_NEXTAUTH_SECRET
DOCUMENSO_SECRET=$DOCUMENSO_SECRET
DOCUMENSO_ENCRYPTION_KEY=$DOCUMENSO_ENCRYPTION_KEY
DOCUMENSO_ENCRYPTION_SECONDARY_KEY=$DOCUMENSO_ENCRYPTION_SECONDARY_KEY
DOCUMENSO_PUBLIC_URL=http://141.253.112.81:3001
ENV
  chmod 600 "$STACK_DIR/.env"
  echo "    stack .env written (strong secrets)"
else
  echo "    stack .env already present (kept)"
fi

cat > "$STACK_DIR/searxng/settings.yml" <<YML
use_default_settings: true
general:
  instance_name: "DevSolve Enrichment Search"
server:
  secret_key: "$SEARXNG_SECRET"
  limiter: false
search:
  formats: [html, json]
  safe_search: 0
  default_lang: "en"
ui:
  static_use_hash: true
YML

echo "==> Starting stack (SearXNG + Crawl4AI + Documenso + n8n)"
cd "$STACK_DIR"
docker compose -f docker-compose.stack.yml up -d

echo "==> Health summary"
for pair in "nv-searxng 8080" "nv-crawl4ai 11235" "nv-documenso 3001" "nv-n8n 5678"; do
  set -- $pair
  name="$1"; port="$2"
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 8 "http://127.0.0.1:$port/" || echo "000")
  echo "    $name : HTTP $code"
done