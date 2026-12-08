#!/usr/bin/env bash
set -euo pipefail

for endpoint in   8428/health   8429/health   8880/health   9093/-/ready    9428/health   3200/ready   3000/api/health   9115/-/healthy; do
  curl -fsS --max-time 5 "http://127.0.0.1:$endpoint" >/dev/null
  printf 'OK %s\n' "$endpoint"
done

curl -fsS --max-time 5 http://127.0.0.1:8429/api/v1/targets |
  jq -e '.data.activeTargets | length > 0 and all(.health == "up")' >/dev/null
printf 'OK vmagent targets\n'
exec bash "$(dirname "$0")/check_dashboards.sh"
