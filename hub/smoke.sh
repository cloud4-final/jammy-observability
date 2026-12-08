#!/usr/bin/env bash
set -euo pipefail

for endpoint in   8428/health   8429/health   8880/health   9093/-/ready    9428/health   3200/ready   3000/api/health   9115/-/healthy; do
  curl -fsS --max-time 5 "http://127.0.0.1:$endpoint" >/dev/null
  printf 'OK %s\n' "$endpoint"
done

curl -fsS --max-time 5 http://127.0.0.1:8429/api/v1/targets | python3 -c '
import json
import sys

# Match scrape.yml and its file-SD inventories even when vmagent cannot load one.
expected_by_job = {
    "alertmanager": ("127.0.0.1:9093",),
    "victorialogs": ("127.0.0.1:9428",),
    "tempo": ("127.0.0.1:3200",),
    "grafana": ("127.0.0.1:3000",),
    "node": (
        "127.0.0.1:9100", "100.105.186.89:9100", "100.79.12.79:9100",
        "100.111.251.123:9100", "100.75.178.67:9100", "100.66.19.28:9100",
    ),
    "blackbox_icmp": ("100.105.186.89", "100.79.12.79", "100.111.251.123"),
    "vmagent": ("127.0.0.1:8429",),
    "vmalert": ("127.0.0.1:8880",),
    "victoriametrics": ("127.0.0.1:8428",),
    "blackbox_path": (
        "100.105.186.89", "100.79.12.79", "100.111.251.123", "100.75.178.67", "100.66.19.28",
    ),
}
expected = {(job, address) for job, addresses in expected_by_job.items() for address in addresses}
payload = json.load(sys.stdin)
if payload.get("status") != "success":
    sys.exit("ERROR: vmagent targets API reported failure")
active = set()
unhealthy = []
for target in payload["data"]["activeTargets"]:
    job = target["scrapePool"]
    address = target["discoveredLabels"]["__address__"]
    active.add((job, address))
    if target["health"] != "up":
        unhealthy.append((job, address))
missing = expected - active
for job, address in sorted(missing):
    print(f"missing: {job} {address}", file=sys.stderr)
for job, address in sorted(unhealthy):
    print(f"down: {job} {address}", file=sys.stderr)
if missing or unhealthy:
    sys.exit(1)
print(f"OK vmagent targets ({len(expected)} expected, {len(active)} active)")
'
exec bash "$(dirname "$0")/check_dashboards.sh"
