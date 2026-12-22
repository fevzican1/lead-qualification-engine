#!/usr/bin/env bash
set -euo pipefail

# Push submitted leads to Oracle ingest API
# This script is called from GitHub Actions form-worker.yml

if [ ! -s results.json ]; then
  echo "::error::results.json is missing or empty"
  exit 1
fi

EXPECTED_SUBMITTED="$(python - <<'PY'
import json
from pathlib import Path

payload = json.loads(Path("results.json").read_text(encoding="utf-8"))
if not isinstance(payload, dict) or not isinstance(payload.get("leads"), list):
    raise SystemExit("results.json must contain a leads array")

leads = payload["leads"]
if any(not isinstance(lead, dict) for lead in leads):
    raise SystemExit("results.json leads must all be objects")
if any(lead.get("status") not in {"submitted", "submitted_confirmed"} for lead in leads):
    raise SystemExit("results.json contains a lead without a submitted status")
if any(not str(lead.get("url") or "").startswith(("http://", "https://")) for lead in leads):
    raise SystemExit("results.json contains a submitted lead without a valid URL")

expected = payload.get("submitted")
if isinstance(expected, bool) or not isinstance(expected, int) or expected != len(leads):
    raise SystemExit("results.json submitted count does not match its leads array")
print(expected)
PY
)"

if [ "$EXPECTED_SUBMITTED" -eq 0 ]; then
  echo "No submitted leads — nothing to push"
  exit 0
fi

if [ -z "${ORACLE_HOST:-}" ] || [ -z "${ORACLE_SSH_KEY:-}" ]; then
  echo "::error::Oracle host/key secrets are missing; submitted results were not ingested"
  exit 1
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

# Execute Oracle ingest and retain its response for completeness verification.
RESPONSE="$(
ssh -i ~/.ssh/oracle.key -o StrictHostKeyChecking=accept-new -o IdentitiesOnly=yes \
  -o ConnectTimeout=12 -o BatchMode=yes \
  "${USER}@${ORACLE_HOST}" 'bash -s' <<'REMOTE'
set -euo pipefail
TOKEN="$(
  awk -F= '$1 == "INGEST_API_TOKEN" {sub(/^[^=]*=/, ""); gsub(/\r|"/, ""); print; exit}' \
    /opt/devsolve/.env 2>/dev/null
)"
if [ -z "$TOKEN" ]; then
  echo "INGEST_API_TOKEN is missing from /opt/devsolve/.env" >&2
  exit 1
fi
curl -fsS -X POST http://127.0.0.1:8787/api/v1/ingest/results \
  -H "Authorization: Bearer ${TOKEN}" \
  -H 'Content-Type: application/json' \
  --data-binary @/tmp/form_worker_results.json
REMOTE
)"
printf '%s\n' "$RESPONSE"

python - "$EXPECTED_SUBMITTED" "$RESPONSE" <<'PY'
import json
import sys

expected = int(sys.argv[1])
response = json.loads(sys.argv[2])
if not isinstance(response, dict) or response.get("ok") is not True:
    raise SystemExit("Oracle ingest did not confirm success")
if response.get("merged") != expected or response.get("submitted") != expected:
    raise SystemExit(
        f"Oracle ingest was incomplete: expected {expected}, "
        f"merged={response.get('merged')}, submitted={response.get('submitted')}"
    )
print(f"Oracle confirmed all {expected} submitted leads")
PY
