#!/usr/bin/env bash
set -euo pipefail

# Push submitted leads to Oracle ingest API
# This script is called from GitHub Actions form-worker.yml

if [ ! -s results.json ]; then
  echo "No results — nothing to push"
  exit 0
fi

if [ -z "${ORACLE_HOST:-}" ] || [ -z "${ORACLE_SSH_KEY:-}" ]; then
  echo "Oracle secrets missing — results stay in artifact only"
  exit 0
fi

USER="${ORACLE_USER:-ubuntu}"

# Set up SSH
mkdir -p ~/.ssh
printf '%s\n' "$ORACLE_SSH_KEY" > ~/.ssh/oracle.key
chmod 600 ~/.ssh/oracle.key
ssh-keyscan -T 8 -H "$ORACLE_HOST" >> ~/.ssh/known_hosts 2>/dev/null || true

# Copy results to Oracle host
scp -i ~/.ssh/oracle.key -o StrictHostKeyChecking=accept-new -o IdentitiesOnly=yes \
  -o ConnectTimeout=12 -o BatchMode=yes \
  results.json "${USER}@${ORACLE_HOST}:/tmp/form_worker_results.json"

# Execute Oracle ingest
ssh -i ~/.ssh/oracle.key -o StrictHostKeyChecking=accept-new -o IdentitiesOnly=yes \
  -o ConnectTimeout=12 -o BatchMode=yes \
  "${USER}@${ORACLE_HOST}" bash -s <<'REMOTE_SCRIPT'
set -euo pipefail

TOKEN="$(sed -n 's/^INGEST_API_TOKEN=//p' /opt/devsolve/.env 2>/dev/null | head -n 1 | tr -d '\r\"')"
if [ -z "$TOKEN" ]; then
  echo "INGEST_API_TOKEN missing on Oracle host" >&2
  exit 1
fi

curl -fsS -X POST http://127.0.0.1:8787/api/v1/ingest/results \
  -H "Authorization: Bearer ${TOKEN}" \
  -H 'Content-Type: application/json' \
  --data-binary @/tmp/form_worker_results.json
echo 'INGEST_RESULTS_OK'
REMOTE_SCRIPT
