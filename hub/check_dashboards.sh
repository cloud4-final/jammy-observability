#!/usr/bin/env bash
set -euo pipefail

GRAFANA_URL="${GRAFANA_URL:-http://127.0.0.1:3000}"
PROMETHEUS_URL="${PROMETHEUS_URL:-http://127.0.0.1:8428}"
VLOGS_URL="${VLOGS_URL:-http://127.0.0.1:9428}"
SECRETS_DIR="${SECRETS_DIR:-/opt/jammy-obs/secrets}"
ADMIN_USER="${ADMIN_USER:-admin}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"
export -n ADMIN_PASSWORD
CHECK_REPLAY=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --grafana-url) GRAFANA_URL="$2"; shift 2 ;;
    --prometheus-url) PROMETHEUS_URL="$2"; shift 2 ;;
    --vlogs-url) VLOGS_URL="$2"; shift 2 ;;
    --secrets-dir) SECRETS_DIR="$2"; shift 2 ;;
    --password) ADMIN_PASSWORD="$2"; shift 2 ;;
    --check-replay) CHECK_REPLAY=true; shift ;;
    -h|--help)
      echo "Usage: $0 [--grafana-url <url>] [--prometheus-url <url>] [--vlogs-url <url>] [--secrets-dir <dir>] [--check-replay]"
      echo "Use the password file or ADMIN_PASSWORD. The legacy --password argument exposes the password in the shell command line."
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

python3 - "${GRAFANA_URL}" "${PROMETHEUS_URL}" "${VLOGS_URL}" "${ADMIN_USER}" \
  "${SECRETS_DIR}" "${CHECK_REPLAY}" 3< <(printf '%s' "${ADMIN_PASSWORD}") <<'PY'
import base64
import datetime
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.parse
import urllib.request

grafana_url, prom_url, vlogs_url, admin_user, secrets_dir, check_replay = sys.argv[1:]
with os.fdopen(3, encoding="utf-8") as password_input:
    admin_pass = password_input.read()
if not admin_pass:
    pass_file = Path(secrets_dir) / "grafana_admin_password"
    try:
        admin_pass = pass_file.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as ex:
        sys.exit(f"ERROR: {ex}")
auth = base64.b64encode(f"{admin_user}:{admin_pass}".encode()).decode()

FOLDER_BY_UID = {
    "jammy-fleet-overview": "01. Overview",
    "jammy-service-health": "01. Overview",
    "jammy-dr-ha": "01. Overview",
    "jammy-operator-overview": "01. Overview",
    "jammy-signal-traffic": "02. By Signal",
    "jammy-signal-latency": "02. By Signal",
    "jammy-signal-errors": "02. By Signal",
    "jammy-signal-fleet-hosts": "02. By Signal",
    "jammy-host-detail": "03. By Server & Service",
    "jammy-k8s-node": "03. By Server & Service",
    "jammy-service-detail": "03. By Server & Service",
    "jammy-workload-detail": "03. By Server & Service",
    "jammy-postgres": "04. Infrastructure",
    "jammy-nats": "04. Infrastructure",
    "jammy-network-paths": "04. Infrastructure",
    "jammy-obs-hub": "04. Infrastructure",
    "jammy-infra-optimal": "01. Overview",
    "jammy-exp-compare": "05. Experiments",
}
LEGACY_UIDS = {
    "jammy-noc", "jammy-app", "jammy-db", "jammy-network", "jammy-network-overview",
    "jammy-vms", "platform-overview", "data-pipeline", "control-path",
    "experiment-run", "experiment-lab", "sre-saturation", "topology-and-logs",
}


class NoGrafanaRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


grafana_opener = urllib.request.build_opener(NoGrafanaRedirect())


def gapi(path):
    req = urllib.request.Request(f"{grafana_url}{path}", headers={"Authorization": f"Basic {auth}"})
    with grafana_opener.open(req, timeout=10) as r:
        return json.load(r)

search = gapi("/api/search?type=dash-db")
live_uids = {d["uid"] for d in search}
live_folders = {f["title"] for f in gapi("/api/folders")}

errors = []
if missing := sorted(FOLDER_BY_UID.keys() - live_uids):
    errors.append(f"Missing dashboards: {missing}")
if leftover := sorted(LEGACY_UIDS & live_uids):
    errors.append(f"Legacy dashboards still present: {leftover}")
if missing_folders := sorted(set(FOLDER_BY_UID.values()) - live_folders):
    errors.append(f"Missing folders: {missing_folders}")

def walk_panels(panels):
    for p in panels:
        yield p
        if p.get("panels"):
            yield from walk_panels(p["panels"])

now_ts = int(time.time())
hub_log_checked = False
metric_check = urllib.parse.urlencode({
    "query": 'max(last_over_time(up{job="vmagent",site="jammy-obs"}[2m])) == 1',
    "time": now_ts,
})
with urllib.request.urlopen(f"{prom_url}/api/v1/query?{metric_check}", timeout=10) as r:
    if not json.load(r)["data"]["result"]:
        errors.append("VictoriaMetrics: no healthy vmagent sample in the last 2 minutes")
    else:
        print("OK VictoriaMetrics ingest (vmagent sample within 2 minutes)")

for uid in sorted(FOLDER_BY_UID.keys() & live_uids):
    payload = gapi(f"/api/dashboards/uid/{uid}")
    d = payload["dashboard"]
    print(f"\n--- [{d.get('title')}] (uid={uid}) ---")
    expected_folder = FOLDER_BY_UID[uid]
    folder = payload.get("meta", {}).get("folderTitle")
    if folder != expected_folder:
        errors.append(f"{uid}: expected folder {expected_folder!r}, got {folder!r}")
    replay = uid == "jammy-exp-compare"
    config_only = replay and check_replay != "true"

    t_cfg = d.get("time", {})
    start_ts, end_ts = now_ts - 3600, now_ts
    if replay:
        try:
            start, end = (
                datetime.datetime.fromisoformat(t_cfg[key].replace("Z", "+00:00"))
                for key in ("from", "to")
            )
            if start.utcoffset() is None or end.utcoffset() is None or start >= end:
                raise ValueError("expected an ordered absolute time range")
            start_ts, end_ts = int(start.timestamp()), int(end.timestamp())
        except (KeyError, ValueError) as ex:
            errors.append(f"{uid}: invalid replay window: {ex}")
            continue

    def subst_vars(s):
        for k, val in var_map.items():
            s = s.replace("${" + k + ":regex}", val).replace("${" + k + ":raw}", val).replace("${" + k + "}", val).replace("$" + k, val)
        return s

    var_map = {}
    var_values = {}
    for v in d.get("templating", {}).get("list", []):
        v_name = v["name"]
        if replay and v_name in {"run_id", "arm"} and v.get("type") != "query":
            errors.append(f"{uid}: expected a query variable for ${v_name}")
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
            if replay:
                if not m:
                    errors.append(f"{uid}: invalid replay query for ${v_name}")
                if config_only:
                    continue
            if m:
                sel, lbl = m.group(1), m.group(2)
                params = {"start": str(start_ts), "end": str(end_ts)}
                if sel:
                    params["match[]"] = subst_vars(sel)
                url = f"{prom_url}/api/v1/label/{lbl}/values?" + urllib.parse.urlencode(params)
                with urllib.request.urlopen(url, timeout=10) as r:
                    vals = json.load(r).get("data", [])
                var_values[v_name] = vals
                print(f"  Variable ${v_name}: {len(vals)} values (default={var_map[v_name]})")
                if not vals:
                    errors.append(f"{uid}: variable ${v_name} returned 0 values")

    if replay and not {"run_id", "arm"} <= var_map.keys():
        errors.append(f"{uid}: missing run_id or arm replay variable")
    metric_targets = 0
    replay_series = 0
    def expand_repeats(panels):
        """A repeated panel is checked once per variable value, with that value in place of the variable."""
        for p in walk_panels(panels):
            rv = p.get("repeat")
            if not (rv and var_values.get(rv)):
                yield p
                continue
            for val in var_values[rv]:
                q = json.loads(json.dumps(p))
                q.pop("repeat")
                q["title"] = q.get("title", "").replace("$" + rv, val)
                for t in q.get("targets", []):
                    t["expr"] = t.get("expr", "").replace("${" + rv + "}", val).replace("$" + rv, val)
                yield q

    for panel in expand_repeats(d.get("panels", [])):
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
            if replay and ds_uid in ("prometheus", "jammy-metrics") and expr.strip():
                metric_targets += 1
            if config_only:
                if ds_uid not in ("prometheus", "jammy-metrics") or not expr.strip():
                    errors.append(f"{uid}/{ptitle}: missing replay metric query or datasource")
                continue
            if ds_uid == "victorialogs":
                require_logs = uid == "jammy-obs-hub" and expr.strip() == "*"
                hub_log_checked |= require_logs
                url = f"{vlogs_url}/select/logsql/query?" + urllib.parse.urlencode({
                    "query": expr,
                    "limit": "5",
                    "start": datetime.datetime.fromtimestamp(start_ts, datetime.timezone.utc).isoformat(),
                    "end": datetime.datetime.fromtimestamp(end_ts, datetime.timezone.utc).isoformat(),
                })
                try:
                    with urllib.request.urlopen(url, timeout=10) as r:
                        lines = [ln for ln in r.read().decode("utf-8", "replace").splitlines() if ln.strip()]
                    if require_logs and not lines:
                        errors.append(f"{uid}/{ptitle}: no logs in the last hour")
                    else:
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
        if config_only:
            continue
        if replay:
            replay_series += total_series
        if ptype in ("timeseries", "state-timeline"):
            print(f"  {ptitle}: {total_series} series (range)")
            if total_series > 8:
                errors.append(f"{uid}/{ptitle}: {total_series} series exceeds max 8 cap")
        elif ptype != "logs":
            print(f"  {ptitle}: {total_series} series")
    if replay:
        if not metric_targets:
            errors.append(f"{uid}: missing replay metric targets")
        if config_only:
            print("  Replay configuration checked (use --check-replay to query historical data)")
        elif not replay_series:
            errors.append(f"{uid}: no series in the replay window")

if not hub_log_checked and "jammy-obs-hub" in live_uids:
    errors.append("jammy-obs-hub: missing VictoriaLogs catch-all query")
if errors:
    print("\nFAILURES:", file=sys.stderr)
    for e in errors:
        print(" -", e, file=sys.stderr)
    sys.exit(1)
print("\nPASS: 17 dashboards, 5 folders, VictoriaMetrics ingest and recent VictoriaLogs verified.")
PY
