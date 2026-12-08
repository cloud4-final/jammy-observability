#!/usr/bin/env bash
# Usage: annotate.sh "<text>" <tag>   (tag: deploy|experiment|failover)
# Posts a global Grafana annotation (time=now). Prints only the annotation id.
set -euo pipefail
[ $# -eq 2 ] || { echo "usage: $0 \"<text>\" <deploy|experiment|failover>" >&2; exit 2; }
PW_FILE="${GRAFANA_PW_FILE:-/opt/jammy-obs/secrets/grafana_admin_password}"
GRAFANA_URL="${GRAFANA_URL:-http://127.0.0.1:3000}"
body=$(jq -n --arg t "$1" --arg g "$2" "{text:\$t,tags:[\$g]}")
curl -fsS -X POST "$GRAFANA_URL/api/annotations" -H "Content-Type: application/json" \
  -K <(printf "user = \"admin:%s\"\n" "$(cat "$PW_FILE")") -d "$body" | jq -r .id
