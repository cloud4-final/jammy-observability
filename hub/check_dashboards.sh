#!/usr/bin/env bash
set -euo pipefail

GRAFANA_URL="${GRAFANA_URL:-http://127.0.0.1:3000}"
PROMETHEUS_URL="${PROMETHEUS_URL:-http://127.0.0.1:8428}"
VLOGS_URL="${VLOGS_URL:-http://127.0.0.1:9428}"
SECRETS_DIR="${SECRETS_DIR:-/opt/jammy-obs/secrets}"
ADMIN_USER="${ADMIN_USER:-admin}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --grafana-url) GRAFANA_URL="$2"; shift 2 ;;
    --prometheus-url) PROMETHEUS_URL="$2"; shift 2 ;;
    --vlogs-url) VLOGS_URL="$2"; shift 2 ;;
    --secrets-dir) SECRETS_DIR="$2"; shift 2 ;;
    --password) ADMIN_PASSWORD="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: $0 [--grafana-url <url>] [--prometheus-url <url>] [--vlogs-url <url>] [--secrets-dir <dir>] [--password <pass>]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "${ADMIN_PASSWORD}" ]]; then
  PASS_FILE="${SECRETS_DIR}/grafana_admin_password"
  if [[ -f "${PASS_FILE}" ]]; then
    ADMIN_PASSWORD="$(tr -d '\r\n' < "${PASS_FILE}")"
  else
    echo "ERROR: Grafana admin password file not found: ${PASS_FILE}" >&2
    exit 1
  fi
fi

python3 - "${GRAFANA_URL}" "${PROMETHEUS_URL}" "${VLOGS_URL}" "${ADMIN_USER}" "${ADMIN_PASSWORD}" <<'PY'
import base64
import datetime
import json
import re
import sys
import time
import urllib.parse
import urllib.request

grafana_url, prom_url, vlogs_url, admin_user, admin_pass = sys.argv[1:6]
auth = base64.b64encode(f"{admin_user}:{admin_pass}".encode()).decode()

EXPECTED_UIDS = {
    "jammy-fleet-overview",
    "jammy-signal-traffic",
    "jammy-signal-latency",
    "jammy-signal-errors",
    "jammy-signal-fleet-hosts",
    "jammy-host-detail",
    "jammy-k8s-node",
    "jammy-service-detail",
    "jammy-postgres",
    "jammy-nats",
    "jammy-network-paths",
    "jammy-obs-hub",
    "jammy-exp-compare",
}
LEGACY_UIDS = {
    "jammy-noc", "jammy-app", "jammy-db", "jammy-network", "jammy-network-overview",
    "jammy-vms", "platform-overview", "data-pipeline", "control-path",
    "experiment-run", "experiment-lab", "sre-saturation", "topology-and-logs",
}
EXPECTED_FOLDERS = {
    "01. Overview",
    "02. By Signal",
    "03. By Server & Service",
    "04. Infrastructure",
    "05. Experiments",
}

def gapi(path):
    req = urllib.request.Request(f"{grafana_url}{path}", headers={"Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)

search = gapi("/api/search?type=dash-db")
live_uids = {d["uid"] for d in search}
live_folders = {f["title"] for f in gapi("/api/folders")}

errors = []
if missing := sorted(EXPECTED_UIDS - live_uids):
    errors.append(f"Missing dashboards: {missing}")
if leftover := sorted(LEGACY_UIDS & live_uids):
    errors.append(f"Legacy dashboards still present: {leftover}")
if missing_folders := sorted(EXPECTED_FOLDERS - live_folders):
    errors.append(f"Missing folders: {missing_folders}")

def walk_panels(panels):
    for p in panels:
        yield p
        if p.get("panels"):
            yield from walk_panels(p["panels"])

now_ts = int(time.time())

for uid in sorted(EXPECTED_UIDS & live_uids):
    payload = gapi(f"/api/dashboards/uid/{uid}")
    d = payload["dashboard"]
    print(f"\n--- [{d.get('title')}] (uid={uid}) ---")
    # Resolve time window
    t_cfg = d.get("time", {})
    if t_cfg.get("from", "").startswith("2026-"):
        start_ts = int(datetime.datetime.fromisoformat(t_cfg["from"].replace("Z", "+00:00")).timestamp())
        end_ts = int(datetime.datetime.fromisoformat(t_cfg["to"].replace("Z", "+00:00")).timestamp())
    else:
        start_ts = now_ts - 3600
        end_ts = now_ts

    def subst_vars(s):
        for k, val in var_map.items():
            s = s.replace("${" + k + ":regex}", val).replace("${" + k + "}", val).replace("$" + k, val)
        return s

    var_map = {}
    for v in d.get("templating", {}).get("list", []):
        v_name = v["name"]
        cur = v.get("current", {}).get("value")
        if cur in (None, ""):
            errors.append(f"{uid}: empty current.value for ${v_name}")
            continue
        if cur == "$__all":
            var_map[v_name] = v.get("allValue") or ".*"
        elif isinstance(cur, list):
            var_map[v_name] = "|".join(str(x) for x in cur)
        else:
            var_map[v_name] = str(cur)
        if v.get("type") == "query":
            q_raw = v.get("query", "")
            q_str = q_raw.get("query", "") if isinstance(q_raw, dict) else str(q_raw)
            m = re.match(r"^label_values\((?:(.+),\s*)?([a-zA-Z_0-9]+)\)$", q_str.strip())
            if m:
                sel, lbl = m.group(1), m.group(2)
                params = {"start": str(start_ts), "end": str(end_ts)}
                if sel:
                    params["match[]"] = subst_vars(sel)
                url = f"{prom_url}/api/v1/label/{lbl}/values?" + urllib.parse.urlencode(params)
                with urllib.request.urlopen(url, timeout=10) as r:
                    vals = json.load(r).get("data", [])
                print(f"  Variable ${v_name}: {len(vals)} values (default={var_map[v_name]})")
                if not vals:
                    errors.append(f"{uid}: variable ${v_name} returned 0 values")

    for panel in walk_panels(d.get("panels", [])):
        ptype = panel.get("type")
        ptitle = panel.get("title", "")
        if ptype in ("row", "text", "alertlist"):
            continue
        total_series = 0
        for t in panel.get("targets", []):
            ds = t.get("datasource", panel.get("datasource", {}))
            ds_uid = ds.get("uid") if isinstance(ds, dict) else ds
            expr = subst_vars(t.get("expr", ""))
            expr = expr.replace("$__rate_interval", "2m").replace("$__interval", "1m").replace("$__range", "1h")
            if ds_uid == "victorialogs":
                url = f"{vlogs_url}/select/logsql/query?" + urllib.parse.urlencode({"query": expr, "limit": "5"})
                try:
                    with urllib.request.urlopen(url, timeout=10) as r:
                        lines = [ln for ln in r.read().decode("utf-8", "replace").splitlines() if ln.strip()]
                    print(f"  {ptitle}: {len(lines)} log lines (VictoriaLogs OK)")
                except Exception as ex:
                    errors.append(f"{uid}/{ptitle}: VictoriaLogs error {ex}")
            elif ds_uid in ("prometheus", "jammy-metrics"):
                if ptype in ("timeseries", "state-timeline"):
                    url = f"{prom_url}/api/v1/query_range?" + urllib.parse.urlencode(
                        {"query": expr, "start": str(start_ts), "end": str(end_ts), "step": "60"}
                    )
                else:
                    url = f"{prom_url}/api/v1/query?" + urllib.parse.urlencode({"query": expr, "time": str(end_ts)})
                try:
                    with urllib.request.urlopen(url, timeout=15) as r:
                        res = json.load(r)["data"]["result"]
                    total_series += len(res)
                except Exception as ex:
                    errors.append(f"{uid}/{ptitle} [{t.get('refId','A')}]: PromQL error {ex}")
        if ptype in ("timeseries", "state-timeline"):
            print(f"  {ptitle}: {total_series} series (range)")
            if total_series > 8:
                errors.append(f"{uid}/{ptitle}: {total_series} series exceeds max 8 cap")
        elif ptype != "logs":
            print(f"  {ptitle}: {total_series} series")

if errors:
    print("\nFAILURES:", file=sys.stderr)
    for e in errors:
        print(" -", e, file=sys.stderr)
    sys.exit(1)
print("\nPASS: All 13 enterprise dashboards verified (0 errors, <=8 series/chart, 5 folders).")
PY
