#!/usr/bin/env python3
"""Generate the overview, detail and DR/HA Grafana dashboards (redesign 2026-12-10).

Usage: python3 tools/gen_dashboards.py [repo_root]

Writes:
  hub/grafana/dashboards/01. Overview/service-health.json        (uid jammy-service-health)
  hub/grafana/dashboards/04. Infrastructure/infra-optimal.json   (uid jammy-infra-optimal)
  hub/grafana/dashboards/03. By Server & Service/workload-detail.json (uid jammy-workload-detail)
  hub/grafana/dashboards/01. Overview/dr-ha.json                  (uid jammy-dr-ha)
  hub/grafana/dashboards/01. Overview/fleet-overview.json         (uid jammy-fleet-overview)

Principles (design doc §3, §10-§13): overview = "is anything wrong, and where", detail = "what exactly";
color means state only; healthy is quiet; missing data is grey, never a green 0.
"""
import copy
import json
import re
import sys
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]) / "hub/grafana/dashboards"
DS = {"type": "prometheus", "uid": "prometheus"}

A_BLUE = "#3274D9"
OK_BG, WARN, CRIT, STANDBY, GREY = "#24452F", "#E0B400", "#C4162A", "#3D5A80", "#4A4A4A"
GREEN_C = "#2F7D3A"  # Fleet Overview board: a healthy part is explicitly green
INFO_BLUE = "#5794F2"

SITE_A_RE = "jammy-a|jammy-main|jammy-a1|jammy-a2"
SITE_B_RE = "jammy-b|jammy-b1|jammy-b2"
SITE_ALL_RE = f"{SITE_A_RE}|{SITE_B_RE}"
DETAIL_UID = "jammy-workload-detail"
RI = "$__rate_interval"

_ids = iter(())


# ------------------------------------------------------------------ helpers
def site(e, a="jammy-a", b="jammy-b"):
    """Add label s = 'Site A' / 'Site B' from the site label."""
    return f'label_replace(label_replace({e}, "s", "Site A", "site", "{a}"), "s", "Site B", "site", "{b}")'


def host_site(e):
    return site(e, "jammy-(main|a1|a2)", "jammy-b[12]")


def th(*steps):
    """th(base_color, (value, color), ...)"""
    out = [{"color": steps[0], "value": None}]
    out += [{"color": c, "value": v} for v, c in steps[1:]]
    return {"mode": "absolute", "steps": out}


TH_LOW = lambda y, r, base="green": th(base, (y, "yellow"), (r, "red"))       # high is bad
TH_HIGH = lambda y, g: th("red", (y, "yellow"), (g, "green"))                 # low is bad
TH_CELL_LOW = lambda y, r: th(OK_BG, (y, WARN), (r, CRIT))                    # matrix cell, high is bad
TH_CELL_HIGH = lambda r, y: th(CRIT, (r, WARN), (y, OK_BG))                   # matrix cell, low is bad


def tgt(expr, legend="", instant=False, table=False, hide=False):
    t = {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": None,
         "range": not (instant or table), "instant": instant or table}
    if table:
        t["format"] = "table"
    if hide:
        t["hide"] = True
    return t


def refs(targets):
    for i, t in enumerate(targets):
        t["refId"] = t["refId"] or chr(65 + i)
    return targets


def ov(match, props, by="byRegexp"):
    return {"matcher": {"id": by, "options": match}, "properties": props}


def color_ov(match, color, by="byRegexp"):
    return ov(match, [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}], by)


def base(ptype, title, desc, pos, targets, unit="short", overrides=(), thresholds=None, decimals=None,
         mappings=None, links=None, no_value=None, **custom):
    x, y, w, h = pos
    p = {"id": next(_ids), "type": ptype, "title": title, "description": desc, "datasource": DS,
         "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": refs(list(targets)),
         "fieldConfig": {"defaults": {"unit": unit, "color": {"mode": "thresholds"},
                                      "thresholds": thresholds or th("green")}, "overrides": list(overrides)},
         "options": {}}
    d = p["fieldConfig"]["defaults"]
    if decimals is not None:
        d["decimals"] = decimals
    if mappings:
        d["mappings"] = mappings
    if links:
        d["links"] = links
    if no_value is not None:
        d["noValue"] = no_value
    if custom:
        d["custom"] = custom
    return p


def ts(title, desc, pos, targets, unit="short", overrides=(), legend=True, decimals=None, softmax=None):
    p = base("timeseries", title, desc, pos, targets, unit, overrides, decimals=decimals,
             drawStyle="line", lineWidth=2, fillOpacity=6, gradientMode="none", showPoints="never",
             spanNulls=True, axisPlacement="auto", axisSoftMin=0, scaleDistribution={"type": "linear"},
             stacking={"mode": "none"}, thresholdsStyle={"mode": "off"})
    if softmax is not None:
        p["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = softmax
    p["fieldConfig"]["defaults"]["color"] = {"mode": "palette-classic"}
    p["options"] = {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": legend},
                    "tooltip": {"mode": "multi", "sort": "desc"}}
    return p


def stat(title, desc, pos, targets, unit="short", thresholds=None, decimals=None, color_mode="value",
         graph="none", text_mode="value", overrides=(), value_size=None, title_size=None, no_value=None,
         mappings=None, links=None, orientation="auto"):
    p = base("stat", title, desc, pos, targets, unit, overrides, thresholds, decimals, mappings, links, no_value)
    p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "colorMode": color_mode, "graphMode": graph, "textMode": text_mode,
                    "justifyMode": "center", "orientation": orientation, "wideLayout": True,
                    "showPercentChange": False, "text": {}}
    if value_size:
        p["options"]["text"]["valueSize"] = value_size
    if title_size:
        p["options"]["text"]["titleSize"] = title_size
    return p


def bars(title, desc, pos, targets, unit, thresholds, decimals=None, vmin=0, vmax=None):
    """Horizontal bar gauge, one bar per series with value text and threshold color (instant queries).

    Bars keep a readable height; when they do not fit, the panel scrolls inside.
    """
    for t in targets:
        t["instant"], t["range"] = True, False
        # "Site A" -> "A" to save label width; sort_desc must stay outermost (label_replace loses the order).
        e = f'label_replace({t["expr"]}, "s", "$1", "s", "Site (.)")'
        # Short service names in bar labels (same abbreviations as the matrix headers).
        e = f'label_replace(label_replace({e}, "service", "instr-api", "service", "instruction-api"), "service", "op-dash", "service", "operator-dashboard")'
        t["expr"] = f'sort_desc({e})'
    p = base("bargauge", title, desc, pos, targets, unit, thresholds=thresholds, decimals=decimals, mappings=NODATA_GREY)
    p["fieldConfig"]["defaults"].update({"min": vmin, "max": vmax})
    p["fieldConfig"]["defaults"]["color"] = {"mode": "thresholds"}
    p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}, "orientation": "horizontal",
                    "displayMode": "basic", "valueMode": "color", "namePlacement": "left", "showUnfilled": True,
                    "sizing": "manual", "minVizHeight": 18, "minVizWidth": 8, "maxVizHeight": 22,
                    "text": {"titleSize": 12, "valueSize": 13}, "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"}}
    return p


def dist_row(expr, signal, danger, danger_lbl, entity_label="h", unit=None, prec=None):
    """One normalized row (% of danger line) with label `r` = '<signal> · <entity> · <danger>'.

    With `unit`, the label reads '<signal> <value><unit> / 경보 <danger>' using the current raw value rounded to `prec`.
    """
    if unit is not None:
        raw = f'topk(1, {expr})'
        top = f'(({raw} / {danger} * 100) + on () group_left (v) (count_values("v", round({raw}, {prec})) * 0))'
        short_e = f'label_replace({top}, "{entity_label}", "${{1}}·${{2}}", "{entity_label}", "([AB])·jammy-(.*)")'
        return f'max by (r) (label_replace({short_e}, "r", "{signal} ${{1}}{unit} / 경보 {danger_lbl}", "v", "(.*)"))'
    top = f'topk(1, {expr}) / {danger} * 100'
    short_e = f'label_replace({top}, "{entity_label}", "${{1}}·${{2}}", "{entity_label}", "([AB])·jammy-(.*)")'
    return f'max by (r) (label_replace({short_e}, "r", "{signal} · ${{1}} · {danger_lbl}", "{entity_label}", "(.*)"))'


def distance_bar(pos, rows, extra_desc="", title="위험까지 거리", head=None):
    """House bargauge showing '% of danger line' across sourced risk signals (one common unit & meaning)."""
    desc = (head + " " + extra_desc) if head else ("각 위험 신호의 현재 최악 값 ÷ 위험선(%). 100%면 위험선 도달, 가까운 순 정렬. "
            "모든 행이 같은 단위('위험선 대비 %')와 같은 의미('얼마나 남았나')를 가져 한 패널에 모았다(서로 다른 단위 혼합 아님). "
            "공통 색상 기준: 70% 이상 노랑(일부 신호는 개별 주의선 비율이 20~80%로 다름), 100% 이상 빨강. " + extra_desc)
    p = bars(title, desc, pos, [tgt(" or ".join(rows), "{{r}}")],
             "percent", th("green", (70, "yellow"), (100, "red")), 0, vmax=100)
    p["options"].update({"minVizHeight": 20, "maxVizHeight": 24, "text": {"titleSize": 12, "valueSize": 12}})
    return p


# Calmer fills than the Grafana defaults for the PR #28 KPI look (design §15.1).
CALM = {"green": "#37743B", "yellow": "#A87F00", "red": "#B3212F", GREY: GREY, "text": "#2F5D9E", INFO_BLUE: "#2F5D9E"}


def kpi(title, desc, x, targets, unit, thresholds, decimals=None, no_value=None, mappings=None,
        text_mode="value", w=4, value_size=30, graph="area"):
    """KPI tile in the PR #28 look: background fill by threshold, sparkline, one number."""
    if isinstance(targets, str):
        targets = [tgt(targets, title)]
    for t in targets:
        t["instant"], t["range"] = False, True
    thresholds = copy.deepcopy(thresholds)
    for step in thresholds["steps"]:
        step["color"] = CALM.get(step["color"], step["color"])
    mappings = copy.deepcopy(mappings)
    for m in mappings or []:
        opts = m["options"].values() if m["type"] == "value" else [m["options"]["result"]]
        for o in opts:
            o["color"] = CALM.get(o.get("color"), o.get("color"))
    return stat(title, desc, (x, 0, w, 3), targets, unit, thresholds, decimals, color_mode="background_solid", graph=graph,
                text_mode=text_mode, value_size=value_size, title_size=12, no_value=no_value, mappings=mappings)


def lines(p, warn, crit, softmax=True, log_floor=None):
    """Dashed warn/critical lines with a faint area above them (R-1). With log_floor, uses log10 axis so small data and lines stay visible."""
    d = p["fieldConfig"]["defaults"]
    d["thresholds"] = th("transparent", (warn, "#E0B400"), (crit, "#C4162A"))
    d["custom"]["thresholdsStyle"] = {"mode": "dashed+area"}
    d["custom"]["fillOpacity"] = 0
    if log_floor is not None:
        d["min"] = log_floor
        d["custom"]["scaleDistribution"] = {"type": "log", "log": 10}
        d["custom"]["axisSoftMax"] = crit * 1.3
        for t in p["targets"]:
            t["expr"] = f'clamp_min(({t["expr"]}), {log_floor})'
    elif softmax:
        d["custom"]["axisSoftMax"] = warn * 0.25
    return p


def mins(cond, window="15m"):
    """Minutes within the window where cond (a 0/1 'bool' expression) held."""
    return f'sum_over_time(({cond})[{window}:1m])'


def risk(pos, items, desc):
    """One colored chip per risk (R-3): state 0 ok, 1 watch, 2 danger, -1 not collected. Detail only when not ok.

    items: (title, state_expr, [detail_expr, ...], detail format using {0}, {1}).
    """
    targets = []
    for title, state, details, fmt in items:
        bad = f'label_replace(({state}) > 0, "t", "{title}", "", "")'
        for i, d in enumerate(details):
            bad = f'({bad}) + on () group_left (d{i}) (count_values("d{i}", round({d})) * 0)'
        if details and "{0}" in fmt:
            bad = f'label_replace({bad}, "t", "{title} · {fmt.replace("{0}", "${1}")}", "d0", "(.*)")'
        ok = f'label_replace(({state}) == 0, "t", "{title}", "", "")'
        none = f'label_replace(vector(-1), "t", "{title}", "", "")'
        targets.append(tgt(f'{bad} or {ok} or on () {none}', "{{t}}", instant=True))
    mapping = [{"type": "value", "options": {
        "-1": {"text": "-", "color": GREY, "index": 0},
        "0": {"text": "OK", "color": OK_BG, "index": 1},
        "1": {"text": "주의", "color": "#A87F00", "index": 2},
        "2": {"text": "위험", "color": "#B3212F", "index": 3}}}]
    return stat("위험 신호", desc, pos, targets, "none", th("transparent"), 0, color_mode="background_solid",
                text_mode="value_and_name", value_size=13, title_size=11, mappings=mapping, orientation="vertical")


# Status cell encoding (C2): color + symbol. 1 ok, 0 down, 0<x<1 partial, -1 DR 대기 (starts on failover), -2 absent by design.
STATUS_MAP = [
    {"type": "value", "options": {
        "1": {"text": "✓", "color": OK_BG, "index": 0},
        "0": {"text": "✗ 장애", "color": CRIT, "index": 1},
        "-1": {"text": "◇ DR 대기", "color": STANDBY, "index": 2},
        "-2": {"text": "- 없음", "color": GREY, "index": 3}}},
    {"type": "range", "options": {"from": 0.01, "to": 0.99, "result": {"text": "! 일부", "color": WARN, "index": 4}}},
    {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "transparent", "index": 5}}},
]
# No data stays grey on KPIs whose healthy base color is green (P8).
NODATA_GREY = [{"type": "special", "options": {"match": "null", "result": {"text": "No data", "color": GREY, "index": 0}}}]
# Ready replica count in a cell: 0 is down, n >= 1 shows "✓ n".
READY_MAP = [
    {"type": "value", "options": {
        "0": {"text": "✗ 0", "color": CRIT, "index": 0},
        "-1": {"text": "◇ DR 대기", "color": STANDBY, "index": 1},
        "-2": {"text": "- 없음", "color": GREY, "index": 2}, "-3": {"text": "? 미수집", "color": GREY, "index": 8}}},
    {"type": "range", "options": {"from": 1, "to": 1, "result": {"text": "✓ 1", "color": OK_BG, "index": 3}}},
    {"type": "range", "options": {"from": 2, "to": 2, "result": {"text": "✓ 2", "color": OK_BG, "index": 4}}},
    {"type": "range", "options": {"from": 3, "to": 99, "result": {"text": "✓ 3+", "color": OK_BG, "index": 5}}},
    {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "transparent", "index": 6}}},
]


def cell(kind="color-background"):
    return {"id": "custom.cellOptions", "value": {"type": kind, "mode": "basic"} if kind == "color-background"
            else {"type": kind}}


def table(title, desc, pos, targets, key, rename, unit="short", thresholds=None, mappings=None, overrides=(),
          sort=None, hidden=(), decimals=None, key_width=None, widths=None):
    """Instant table, one query per column, joined on `key` (outer join, R4).

    rename: {refId: column header}. Link fields listed in `hidden` stay in the frame (custom.hidden, R4).
    """
    for t in targets:
        t["format"], t["instant"], t["range"] = "table", True, False
    # Empty cell = "-" on a neutral background, never a healthy fill (P8).
    null_map = {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "transparent", "index": 99}}}
    mappings = list(mappings or [])
    if not any(m["type"] == "special" for m in mappings):
        mappings.append(null_map)
    p = base("table", title, desc, pos, targets, unit, (), thresholds or th(OK_BG), decimals, mappings)
    p["fieldConfig"]["defaults"]["custom"] = {"align": "center", "cellOptions": {"type": "color-background", "mode": "basic"},
                                              "inspect": False}
    ovs = [ov(key, [cell("auto"), {"id": "custom.align", "value": "left"}] +
              ([{"id": "custom.width", "value": key_width}] if key_width else []), "byName")]
    for name in hidden:
        ovs.append(ov(name, [{"id": "custom.hidden", "value": True}], "byName"))
    for name, px in (widths or {}).items():
        ovs.append(ov(name, [{"id": "custom.width", "value": px}], "byName"))
    p["fieldConfig"]["overrides"] = ovs + list(overrides)
    p["transformations"] = [
        {"id": "joinByField", "options": {"byField": key, "mode": "outer"}},
        {"id": "filterFieldsByName", "options": {"exclude": {"pattern": "^Time.*"}}},
        {"id": "organize", "options": {"renameByName": {(f"Value #{r}" if len(targets) > 1 else "Value"): n for r, n in rename.items()},
                                       "indexByName": {}, "excludeByName": {}}},
    ]
    p["options"] = {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}}
    if sort:
        p["options"]["sortBy"] = [{"displayName": sort[0], "desc": sort[1]}]
    return p


def detail_link(title, node=None, service="${__data.fields.container}", extra=""):
    node_q = f"&var-node={node}" if node else "&var-node=$__all"
    return {"title": title, "targetBlank": False,
            "url": f"/d/{DETAIL_UID}/?${{__url_time_range}}&${{site:queryparam}}{node_q}&var-service={service}{extra}"}


def site_var():
    return {"type": "custom", "name": "site", "label": "사이트", "hide": 0, "multi": False, "includeAll": True,
            "allValue": SITE_ALL_RE, "query": f"Site A : {SITE_A_RE},Site B : {SITE_B_RE}",
            "current": {"text": "All", "value": "$__all"},
            "options": [], "skipUrlSync": False,
            "description": "Site A / Site B. 호스트 site 라벨(jammy-a1 등)과 k8s site 라벨(jammy-a)을 함께 거른다."}


def query_var(name, label, q, include_all=True, multi=True, hide=0):
    return {"type": "query", "name": name, "label": label, "hide": hide, "multi": multi, "includeAll": include_all,
            "allValue": ".*", "datasource": DS, "definition": q, "query": {"query": q, "refId": "v"},
            "refresh": 2, "sort": 1, "regex": "", "current": {"text": "All", "value": "$__all"}, "options": [],
            "skipUrlSync": False}


NODE_OV = []
SHORT_SVC = {"instruction-api": "instr-api", "operator-dashboard": "op-dash", "portal-publisher": "publisher"}
SVC_OV = []


def short_svc(e):
    for full, short in SHORT_SVC.items():
        e = f'label_replace({e}, "container", "{short}", "container", "{full}")'
    return e


def nsite(e):
    """Label s = A / B from the k8s node name (app-main, app-a1 -> A; app-b1 -> B)."""
    return f'label_replace(label_replace({e}, "s", "A", "node", "app-(main|a[12])"), "s", "B", "node", "app-b[12]")'


NODE_NAMES = [{"type": "value", "options": {n: {"text": f"{'B' if '-b' in n else 'A'}·{n}", "index": i}
                                            for i, n in enumerate(["app-main", "app-a1", "app-a2", "app-b1", "app-b2"])}}]
DB_NAMES = [{"type": "value", "options": {n: {"text": f"{'B' if n.endswith('b2') else 'A'}·{n}", "index": i}
                                          for i, n in enumerate(["db-main", "db-a1", "db-a2", "db-b2"])}}]
JS = 'namespace="jammy"'
WD_NS = 'namespace=~"jammy|airflow-test"'
# Staleness guards (P8): an instant value older than the scrape window shows as no data, not the last good value.
WAL_GUARD = 'and on () (time() - max(timestamp(pg_stat_archiver_last_archive_age{job="postgres"})) < 300)'
BK_GUARD = 'and on () (time() - max(timestamp(jammy_pgbackrest_last_success_timestamp_seconds)) < 600)'
# DR model: on failover everything on b1/b2 stops and all Site A services start on Site B. In normal mode these
# services do not run on Site B ("DR 대기"); instruction-api and operator-dashboard run on both sites.
DR_STANDBY = ("ingest", "processor", "archiver", "portal-publisher", "portal-web", "dispatcher")
# Mode: Site B is active when a Site B dispatcher holds the lease or Site B dispatcher replicas are scaled up.
B_ACTIVE = ('(max(jammy_dispatcher_lease_active{site="jammy-b"} == 1) '
            'or max(kube_deployment_spec_replicas{namespace="jammy",site="jammy-b",deployment="jammy-platform-dispatcher"} > 0))')


def by_mode(normal, failover):
    """normal when Site A is active, failover when Site B is active. Both sides must be label-free vectors."""
    return f'(({normal}) unless on () {B_ACTIVE}) or (({failover}) and on () {B_ACTIVE})'


# Risk lines (design §16): danger = the sustained level at which work piles up, warn = 70% of it.
LAG_WARN, LAG_CRIT = 42, 60          # processor 1-minute window, alert ProcessorLagHigh
P95_WARN, P95_CRIT = 0.35, 0.5       # alert IngestHighLatency value (no measured knee)
THR_WARN, THR_CRIT = 0.175, 0.25     # provisional
INGEST_SITE_EPS = 14152              # 20 MB/s per site, verified 15 min, raw leaders split (2026-12-06)


def drain_time(extra="", win=RI):
    """Seconds to drain what is waiting: pending / ack rate, per site and consumer (capped at 1h)."""
    sel = f'job="nats",consumer_name=~"processor|archiver",site=~"$site"{extra}'
    by_ = "max by (site, stream_name, consumer_name)"
    pend = f'{by_} (last_over_time(jetstream_consumer_num_pending{{{sel}}}[2m]))'
    rate = f'{by_} (rate(jetstream_consumer_ack_floor_consumer_seq{{{sel}}}[{win}]))'
    return f'max by (site, consumer_name) (clamp_max({pend} / clamp_min({rate}, 0.01), 3600))'


DRAIN_DESC = ("해소 시간 = 아직 전달 안 된 메시지(pending) ÷ 최근 5분 ack 속도. 점선: 42초 주의, 60초 위험(1분 요약 창, §16). "
              "쌓이는 곳: JetStream raw 스트림의 processor·archiver consumer. 계속 넘으면 처리가 실시간을 못 따라가고, "
              "스트림 한도(6 GiB·6h, DiscardOld)에 닿으면 오래된 원본이 사라진다. 한도까지 남은 시간은 위험 신호 '한도 도달'.")


def to_limit(h):
    """How many disks, streams and DBs reach their limit within h seconds at the current trend."""
    disk = ('count(predict_linear(node_filesystem_avail_bytes{job=~"node|node_datavm",fstype=~"ext4|xfs|btrfs",site=~"$site"}'
            f'[6h], {h}) < 0)')
    sb = 'max by (site, stream_name) (jetstream_stream_total_bytes{job="nats",site=~"$site"})'
    lim = 'max by (site, stream_name) (jetstream_stream_limit_bytes{job="nats",site=~"$site"} > 0)'
    js = f'count(({sb} + clamp_min(deriv({sb}[1h:1m]), 0) * {h}) > {lim})'
    conn = 'sum by (db_node) (pg_stat_activity_count{site=~"$site"})'
    # A connection count jitters; a linear forecast counts only when usage is already above half the limit.
    db = (f'count((predict_linear({conn}[6h:5m], {h}) > max by (db_node) (pg_settings_max_connections)) '
          f'and on (db_node) ({conn} > max by (db_node) (pg_settings_max_connections) / 2))')
    return " + ".join(f"({x} or vector(0))" for x in (disk, js, db))


# Inflow ÷ outflow per buffer (design §18, flow-ratio-inventory.md): above 100% the buffer grows.
# 100% is the steady state (archiver sat above 100% for 169 of 360 minutes, max 101.3%), so danger starts at 102%
# and there is no warn colour below it.
RATIO_CRIT = 1.02


def n_minus_1(r, kind):
    """Site A jammy usage or requests ÷ allocatable left after losing the largest app node."""
    alloc = f'kube_node_status_allocatable{{site="jammy-a",node=~"app-.*",resource="{r}"}}'
    left = f"(sum({alloc}) - max({alloc}))"
    if kind == "요청":
        used = f'sum(kube_pod_container_resource_requests{{{JS},site="jammy-a",resource="{r}"}})'
    elif r == "cpu":
        used = f'sum(rate(container_cpu_usage_seconds_total{{{JS},site="jammy-a",container!=""}}[1m]))'
    else:
        used = f'sum(container_memory_working_set_bytes{{{JS},site="jammy-a",container!=""}})'
    return f"{used} / {left}"


N1_DESC = ("N-1 = Site A jammy의 요청·사용 ÷ 가장 큰 app 노드를 뺀 나머지 할당 가능량. 80% 노랑, 100% 빨강: 넘은 상태에서 "
           "노드 1대를 잃으면 Pod가 Pending으로 쌓이거나 CPU 대기·OOM이 난다.")


def stages(S):
    """name -> (inflow, outflow, noise floor, group). 'pipe' stages go to Service Health, 'dr' to DR·HA."""
    pub = (f'sum by (site) (max by (site, stream_name) (rate(jetstream_stream_last_seq{{stream_name=~"raw-.*"{S}}}[5m])))')

    def ack(c):
        return ('sum by (site) (max by (site, stream_name, consumer_name) (rate(jetstream_consumer_ack_floor_stream_seq'
                f'{{stream_name=~"raw-.*",consumer_name="{c}"{S}}}[5m])))')
    # Per-pod counters use increase() ÷ window, not rate(): after a restart the dead pod's rate lives on for the whole
    # window beside the new pod's and the sum doubles (123% at the 2026-12-10 15:00 rollout).
    http = (f'sum by (site) (increase(http_server_request_duration_seconds_count{{service="ingest",http_route="/v1/batches",'
            f'http_request_method="POST"{S}}}[5m])) / 300')
    portal = f'sum by (site) (increase(jammy_portal_publish_total{{result="ok"{S}}}[5m])) / 300'
    wal = 'max(rate(pg_stat_replication_pg_current_wal_lsn_bytes{db_node="db-main"}[5m]))'
    mirror = lambda x: (f'sum(max by (stream_name) (rate(jetstream_stream_last_seq{{site="{x}",'
                        'stream_name=~"control-jammy-a|evt-.*"}[5m])))')
    out = {"① ingest 게시": (http, pub, 1 / 60, "pipe"), "② processor": (pub, ack("processor"), 1 / 60, "pipe"),
           "③ archiver": (pub, ack("archiver"), 1 / 60, "pipe"),
           "④ portal": (f"{portal} * 0 + 1 / 60", portal, 1 / 60, "pipe"),
           "A→B 스트림": (mirror("jammy-a"), mirror("jammy-b"), 1 / 60, "dr")}
    for db in ("a1", "a2", "b2"):
        lag = f'max(deriv(pg_stat_replication_pg_wal_lsn_diff{{db_node="db-main",application_name="db_{db}"}}[5m]))'
        out[f"WAL→db-{db}"] = (wal, f"clamp_min({wal} - {lag}, 0)", 1000, "dr")
    out["WAL 아카이브"] = (wal, 'max(rate(pg_stat_archiver_archived_count{db_node="db-main"}[5m])) * 16777216', 1000, "dr")
    return out


def ratio15(inn, outf, floor):
    """15 min inflow ÷ outflow; 9.99 = nothing leaves (∞), -1 = inflow below the noise floor (idle)."""
    i, o = f"avg_over_time(({inn})[15m:1m])", f"avg_over_time(({outf})[15m:1m])"
    return f"(clamp_max({i} / clamp_min({o} or {i} * 0, 1e-9), 9.99) and ({i} >= {floor})) or ({i} * 0 - 1)"


def over_minutes(S, crit=RATIO_CRIT):
    """Minutes in the last 15 in which the worst stage was above crit.

    Same boundaries as stages(), written compactly: the chip repeats this text and VictoriaMetrics limits a query to 16 KiB.
    """
    st = stages(S)
    pub = st["② processor"][0]
    ack = ('min by (site) (sum by (site, consumer_name) (max by (site, stream_name, consumer_name) (rate('
           f'jetstream_consumer_ack_floor_stream_seq{{stream_name=~"raw-.*",consumer_name=~"processor|archiver"{S}}}[5m]))))')
    wal = st["WAL 아카이브"][0]
    replay = f'clamp_min({wal} - max(deriv(pg_stat_replication_pg_wal_lsn_diff{{db_node="db-main"}}[5m])), 0)'
    pairs = [st["① ingest 게시"][:3], (pub, ack, 1 / 60), st["④ portal"][:3], st["A→B 스트림"][:3],
             (wal, replay, 1000), st["WAL 아카이브"][:3]]
    parts = [f'label_replace(({i}) / clamp_min({o}, 1e-9) and ({i}) >= {f:.4g}, "k", "{n}", "", "")'
             for n, (i, o, f) in enumerate(pairs)]
    return f'(sum_over_time((max({" or ".join(parts)}) > bool {crit})[15m:1m]) or vector(0))'


RATIO_MAPPINGS = [{"type": "value", "options": {"-1": {"text": "유휴", "color": GREY, "index": 0}}},
                  {"type": "range", "options": {"from": 9.98, "to": 100, "result": {"text": "∞", "color": "red", "index": 1}}}]


# =================================================================== Service Health
def sh_risk(sel, http):
    s_ = 'site=~"$site"'
    p95 = (f'max(histogram_quantile(0.95, sum by (site, service, le) (rate({http}_bucket{{{sel},http_route!="unmatched",'
           f'http_response_status_code!~"5.."}}[1m]))))')
    err = (f'(sum(rate({http}_count{{{sel},http_response_status_code=~"5.."}}[1m])) or sum(rate({http}_count{{{sel}}}[1m])) * 0) '
           f'/ (sum(rate({http}_count{{{sel}}}[1m])) > 0)')
    lag = f'max(max_over_time(jammy_processor_lag_seconds{{{s_}}}[1m]))'
    dep = (f'sum(label_replace(sum(increase(api_s3_error_counter{{job="garage",api_endpoint!="HeadObject",{s_}}}[15m]) '
           f'or increase(api_s3_error_counter{{job="garage",api_endpoint="HeadObject",status_code!="404",{s_}}}[15m])), "k", "a", "", "") '
           f'or label_replace(sum(increase(jammy_processor_batches_total{{result!~"ok|duplicate",{s_}}}[15m])), "k", "b", "", "") '
           f'or label_replace(sum(increase(jammy_archiver_files_total{{result!="ok",{s_}}}[15m])), "k", "c", "", "") '
           f'or label_replace(sum(increase(jammy_ingest_interest_check_errors_total{{{s_}}}[15m])), "k", "d", "", ""))')

    def timed(e, warn, crit):
        m, c = mins(f"{e} > bool {warn}"), mins(f"{e} > bool {crit}")
        return f'({m} > bool 0) + ({c} > bool 4)', m

    items = []
    for title, e, warn, crit in (("응답 지연", p95, P95_WARN, P95_CRIT), ("처리 지연", lag, LAG_WARN, LAG_CRIT)):
        state, m = timed(e, warn, crit)
        items.append((title, state, [m], "{0}/15분"))
    state, m = timed(f'max({drain_time(win="1m")})', LAG_WARN, LAG_CRIT)
    items.append(("적체", state, [m], "{0}/15분"))
    state, m = timed(err, 0.01, 0.05)
    items.append(("서버 오류", state, [m], "{0}/15분"))
    items.append(("의존성 오류", f'({dep} > bool 0) + ({dep} > bool 10)', [dep], "{0}건/15분"))
    sqs_err = f'(sum(increase(jammy_dispatcher_sqs_total{{result="error",{s_}}}[15m])) or sum(increase(jammy_dispatcher_sqs_total{{{s_}}}[15m])) * 0)'
    items.append(("명령 전송", f'({sqs_err} > bool 0) * 2', [sqs_err], "{0}건/15분"))
    near, soon = to_limit(86400), to_limit(259200)
    seal_bad = f'(sum(increase(jammy_archiver_seals_total{{result!="ok",{s_}}}[15m])) or vector(0))'
    seal_ok = f'(sum(increase(jammy_archiver_seals_total{{result="ok",{s_}}}[1h])) or vector(0))'
    stalled = f'(({seal_ok} == bool 0) * (sum(rate(jammy_archiver_rows_total{{{s_}}}[1h])) > bool 0))'
    items.append(("Seal 실패", f'({seal_bad} > bool 0)', [seal_bad], "{0}건"))
    items.append(("Seal 정지", f'2 * {stalled}', [seal_ok], "{0}건/1h"))
    over = over_minutes(',site=~"$site"', crit=1.05)
    items.append(("유입>처리", f'({over} >= bool 3) + ({over} >= bool 10)', [over], "{0}/15분"))
    pods_ = pending_count("," + s_)
    bk = 'max(jammy_dispatcher_control_events_backlog)'
    items.append(("dispatcher 적체", f'(({bk}) > bool 100) + (({bk}) > bool 1000)', [bk], "{0}건"))
    ld = 'sum(jammy_dispatcher_is_leader)'
    items.append(("leader", f'(({ld}) != bool 1) * 2', [ld], "{0}/1"))
    items.append(("재배치 불가", f'({pods_} > bool 0) * 2', [pods_], "{0}개"))
    items.append(("한도 도달", f'(({soon}) > bool 0) + (({near}) > bool 0)', [soon], "{0}곳/72h"))
    af_hb = 'airflow_scheduler_heartbeat{job="airflow"}'
    af_fail = 'sum(increase(airflow_dagrun_failed_count{job="airflow"}[15m])) > bool 0'
    af_imp = 'max(airflow_dag_processing_import_errors{job="airflow"}) > bool 0'
    af_stale = f'((time() - max(timestamp({af_hb}))) > bool 120)'
    af_bad = f'(({af_fail}) or ({af_imp}) or (({af_stale}) and on () (count({af_hb}) > 0)) or vector(0))'
    items.append(("Airflow", f'(({af_bad}) > bool 0) * 2', [af_bad], "{0}"))
    down = f'(count(max by (node) (kube_node_status_condition{{condition="Ready",status="true",{s_}}}) == 0) or max(kube_node_status_condition{{condition="Ready",{s_}}}) * 0)'
    items.insert(0, ("노드 NotReady", f'({down} > bool 0) * 2', [down], "{0}대"))
    return risk((0, 0, 24, 2), items,
                "지금 쌓이고 있는 위험. 분 = 최근 15분 중 선을 넘은 시간, 위험은 4분 넘게. "
                "노드 NotReady: 1대 이상 위험(Pod가 옮겨 갈 곳이 줄어든다, alert NodeNotReady). "
                "응답 지연: 성공 p95 0.35·0.5초 — 요청이 ingest에 쌓이고 발행자 대기·재시도가 는다(alert IngestHighLatency 값, knee 미측정). "
                "처리 지연: processor lag 42·60초 — raw 스트림에 쌓이고 portal 분 집계가 늦는다(1분 창, alert ProcessorLagHigh). "
                "적체: processor·archiver 해소 시간 42·60초 — raw 스트림에 쌓이고 한도에서 오래된 원본이 사라진다(1분 창, §16). "
                "서버 오류: 5xx 1%·5% — 실패 요청이 발행자 버퍼에 쌓여 재전송된다(잠정). "
                "의존성 오류: Garage(정상 존재 확인인 HeadObject 404 제외, 5xx·기타 4xx·timeout만 집계)·processor·archiver·interest 오류 1건·10건 초과 — 업로드·커밋이 밀려 쌓인다(잠정). "
                "명령 전송: 최근 15분 dispatcher SQS 전송 오류 1건 이상 위험(plant simulator 결과 제외) — 제어 명령이 현장에 전달되지 않는다. "
                "유입>처리: 어느 단계든 유입÷처리(5분 rate)가 100%(측정 오차 5% 포함 105%, 최근 24시간 정상 구간의 pub÷ack p99 103.5% 실측 기반)를 넘은 분이 15분 중 3분 이상이면 주의, 10분 이상이면 위험 — 그 단계의 버퍼(JetStream pending, WAL)가 자란다. "
                "재배치 불가: 놓을 노드가 없는 Pending Pod 1개 이상이면 위험 — 그 서비스의 일이 남은 Pod에 쌓인다. "
                "Seal 실패: archiver seal conflict·error 15분에 1건 이상 주의. Seal 정지: 원본 행이 저장되는데 1시간 동안 성공 seal이 없으면 위험(ingest Pod가 바뀌면 이전 Pod의 마지막 시간대는 seal되지 않는다) — 봉인 안 된 구간이 쌓여 파일 확정이 밀린다(잠정). "
                "한도 도달: 지금 추세로 디스크·JetStream 스트림·DB 연결(현재 한도의 절반 넘을 때만)이 72h(주의)·24h(위험) 안에 한도에 닿는 곳 수(백업·운영 대응 시간, 잠정). 색은 정상이 아닐 때만.")


def service_health():
    global _ids
    _ids = iter(range(1, 200))
    http = "http_server_request_duration_seconds"
    sel = 'job="jammy",site=~"$site"'
    panels = []

    # Service status matrix (P3): rows = node (where), columns = service (what), cell = ready replicas.
    # Fallbacks when no ready pod series exists for a cell (mode-aware, see DR_STANDBY / B_ACTIVE).
    svcs = [("ingest", "ingest"), ("processor", "processor"), ("archiver", "archiver"), ("portal-publisher", "publisher"),
            ("portal-web", "portal-web"), ("instruction-api", "instr-api"), ("dispatcher", "dispatcher"),
            ("operator-dashboard", "op-dash")]
    tg = []
    for c, _ in svcs:
        dep = f'kube_deployment_spec_replicas{{{JS},site="jammy-b",deployment="jammy-platform-{c}"}}'
        # Rows come from every k3s app node (kube_node_info), not only from nodes that run jammy pods.
        # Site B node without this service. Normal mode: "DR 대기" (it starts there on failover). Failover mode:
        # "없음" if the service is ready on some Site B node, else 0 (red). A NotReady node is red in any mode.
        nodes = lambda f: f'count by (node) (last_over_time(kube_node_info{{node=~"app-.*",site=~"$site",{f}}}[1d]))'
        b_nodes = nodes('site="jammy-b"')
        running = f'count(kube_pod_container_status_ready{{{JS},site="jammy-b",container="{c}"}} == 1) > 0'
        b_val = by_mode(f"{b_nodes} * 0 - 1",
                        f'(({b_nodes} * 0 - 2) and on () ({running})) or (({b_nodes} * 0) unless on () ({running}))')
        down = f'(max by (node) (kube_node_status_condition{{condition="Ready",status="true",node=~"app-.*",site=~"$site"}}) == 0)'
        b_state = f'({b_val}) and on () count(up{{site=~"$site",site="jammy-b"}}) > 0'
        a_none = nodes('site!="jammy-b"') + " * 0 - 2"
        # Site A rows in failover mode: nodes that ran this service in the last day show 0 (stopped) instead of "-".
        a_stop = (f'(count by (node) (last_over_time(kube_pod_info{{{JS},node!="",site=~"$site",site!="jammy-b",created_by_name=~"jammy-platform-{c}-.*"}}[1d])) * 0) '
                  f'and on () {B_ACTIVE}')
        # Site A kube-state-metrics down: keep the node rows and say "not collected" instead of dropping them.
        a_lost = (f'(count by (node) (last_over_time(kube_pod_info{{{JS},node!="",site=~"$site",site!="jammy-b",created_by_name=~"jammy-platform-{c}-.*"}}[1d])) * 0 - 3) '
                  f'and on () (max(up{{job="kube-state-metrics",site="jammy-a"}}) == 0)')
        node_ok = 'max by (node) (kube_node_status_condition{condition="Ready",status="true"})'
        tg.append(tgt(f'sum by (node) (((kube_pod_container_status_ready{{{JS},site=~"$site",container="{c}"}} unless on (site, pod) kube_pod_deletion_timestamp{{{JS}}}) '
                      f'or kube_pod_container_status_ready{{{JS},site=~"$site",container="{c}"}} * 0) '
                      f'* on (site, pod) group_left (node) kube_pod_info{{{JS}}}) * on (node) group_left () {node_ok} '
                      f'or {down} or {a_stop} or {a_lost} or {b_state} or {a_none}'))
    af_ready = ('min by (node) (kube_pod_status_ready{namespace="airflow-test",condition="true",site=~"$site"} '
                '* on (site, pod) group_left (node) kube_pod_info{namespace="airflow-test",site=~"$site"})')
    af_none = 'count by (node) (last_over_time(kube_node_info{node=~"app-.*",site=~"$site"}[1d])) * 0 - 2'
    tg.append(tgt(f'({af_ready}) or ({af_none})'))
    names = ["ingest", "proc", "arch", "pub", "web", "instr", "disp", "dash", "airflow"]
    panels.append(sh_risk(sel, http))
    # Full coloured cell with a short centred label (design §22.2, user reference: UP / 404 / OK).
    up_c, down_c, dr_c, off_c = "#4E9A47", "#C4162A", "#3871C1", "#3A3D44"
    cells = [{"type": "value", "options": {
        "0": {"text": "DOWN", "color": down_c, "index": 0}, "-1": {"text": "DR", "color": dr_c, "index": 1},
        "-2": {"text": "없음", "color": off_c, "index": 2}, "-3": {"text": "?", "color": off_c, "index": 3},
        "1": {"text": "UP", "color": up_c, "index": 4}, "2": {"text": "UP 2", "color": up_c, "index": 5}}},
        {"type": "range", "options": {"from": 3, "to": 99, "result": {"text": "UP 3+", "color": up_c, "index": 6}}},
        {"type": "special", "options": {"match": "null", "result": {"text": "없음", "color": off_c, "index": 7}}}]
    def cell_link(n, svc):
        tip = f"${{__data.fields.node}} · {svc} · ready ${{__value.raw}} (0=중단, -1=DR 대기, -3=미수집, 빈 값=배치 없음)"
        return {"id": "links", "value": [detail_link(tip, "${__data.fields.node}", svc)]}
    m = table("서비스 상태",
              "행 = 노드(app-main·app-a1·app-a2 = Site A, app-b1·app-b2 = Site B), 열 = 서비스(proc = processor, arch = archiver, pub = portal-publisher, web = portal-web, instr = instruction-api, disp = dispatcher, dash = operator-dashboard). 칸: UP(초록) = ready replica 있음, UP 2 = 2개, DOWN(빨강) = Pod가 있으나 ready 0(노드 NotReady 포함), DR(파랑) = DR 대기, 없음(회색) = 배치 없음, ?(회색) = 지표 미수집. 칸을 누르면 Workload Detail로 간다. 평상시(Site A 활성) Site B 행: DR = 지금 꺼져 있고 failover 때 기동(ingest·processor·archiver·publisher·portal-web·dispatcher). failover(Site B가 lease 보유 또는 B dispatcher replicas > 0) 때는 Site B에 모든 서비스가 있어야 해서 빠진 칸이 빨강, Site A 행은 빨강(중단)으로 바뀐다. 행은 kube_node_info의 app 노드 전부다(jammy pod가 없는 app-b1 포함). b1/b2의 jammy 밖 워크로드는 보지 않는다. 상세는 패널 제목 옆 링크(Workload Detail).",
              (0, 2, 8, 7), tg, "node", dict(zip("ABCDEFGHI", names)), mappings=cells,
              overrides=[ov("node", [{"id": "displayName", "value": "노드"}], "byName")]
              + [ov(n, [{"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "gradient"}}, cell_link(n, c)], "byName")
                 for n, (c, _) in zip(names, svcs + [("api-server|dag-processor|scheduler|postgresql", "airflow")])],
              sort=("노드", False), key_width=76, widths={f"Value #{chr(65 + i)}": 56 for i in range(len(names))})
    m["links"] = [detail_link("Workload Detail 열기", service="$__all")]
    panels.append(m)

    site_node = []
    # Key numbers as bars (user ruling 12-10): one bar per site·service, value text, threshold color.
    # Trends per node stay in Workload Detail (HTTP 요청, p95) and the pipeline row below.
    p95_svc = (f'histogram_quantile(0.95, sum by (site, service, le) (rate({http}_bucket{{{sel},http_route!="unmatched",'
               f'http_response_status_code!~"5.."}}[1m])))')
    p95_svc_ts = (f'histogram_quantile(0.95, sum by (site, service, le) (rate({http}_bucket{{{sel},http_route!="unmatched",'
                  f'http_response_status_code!~"5.."}}[{RI}])))')

    def by_node(e):
        return f'label_replace({site(f"sum by (site, node) ({e})")}, "s", "$1", "s", "Site (.)")'

    def short_site(e):
        return f'label_replace({site(e)}, "s", "$1", "s", "Site (.)")'

    def short_svc_label(e):
        return f'label_replace(label_replace({e}, "service", "instr-api", "service", "instruction-api"), "service", "op-dash", "service", "operator-dashboard")'

    sh_lag_now = by_node(f'max by (site, node) (max_over_time(jammy_processor_lag_seconds{{site=~"$site"}}[5m]))')
    sh_dist = distance_bar(
        (8, 2, 6, 7),
        [dist_row(f'label_join({sh_lag_now}, "h", "·", "s", "node")', "처리 지연", LAG_CRIT, "60s", unit="s", prec=0.01),
         dist_row(f'label_join({short_site(drain_time(win="1m"))}, "h", "·", "s", "consumer_name")', "적체 해소", LAG_CRIT, "60s", unit="s", prec=0.01),
         dist_row(f'label_join({short_svc_label(short_site(p95_svc))}, "h", "·", "s", "service")', "응답 p95", P95_CRIT, "0.5s", unit="s", prec=0.001)],
        "처리 지연(5분 최대, alert ProcessorLagHigh)·적체 해소(1분 창, §16)·응답 p95(1분 창, alert IngestHighLatency).",
        title="경보선 대비 현재값",
        head="행 이름은 가장 나쁜 노드의 현재값과 경보선이고, 막대는 현재값 ÷ 경보선(%)이며 100%면 경보선에 닿은 것이다.")
    sh_dist["options"].update({"minVizHeight": 13, "maxVizHeight": 14, "text": {"titleSize": 10, "valueSize": 11}})
    panels.append(sh_dist)

    grow = (f'max by (site, stream_name, consumer_name) (deriv(jetstream_consumer_num_pending{{job="nats",consumer_name=~"processor|archiver",site=~"$site"}}[{RI}]) '
            f'+ deriv(jetstream_consumer_num_ack_pending{{job="nats",consumer_name=~"processor|archiver",site=~"$site"}}[{RI}]))')
    grow = f'label_replace(label_replace(sum by (site, consumer_name) ({grow}) * 60, "buf", "processor 대기열", "consumer_name", "processor"), "buf", "archiver 대기열", "consumer_name", "archiver")'
    backlog = ts(
        "적체 증가 속도 (건/분)",
        "버퍼별 대기+처리 중 메시지(pending + ack_pending)가 1분에 몇 건 늘거나 줄었는지(최근 구간 기울기). 0이면 들어오는 만큼 처리해 균형, 양수면 쌓이는 중, 음수면 해소 중. "
        "processor 대기열 = 수신 데이터 처리 대기, archiver 대기열 = S3 보관 대기. 포털 발행은 '데이터 신선도'에서 본다.",
        (14, 2, 5, 7), [tgt(short_site(grow), "{{s}}·{{buf}}")], "suffix:/min")
    backlog["fieldConfig"]["defaults"]["thresholds"] = th("transparent", (0, "#808080"))
    backlog["fieldConfig"]["defaults"]["custom"].update({"thresholdsStyle": {"mode": "line"}, "fillOpacity": 0, "lineWidth": 2})
    backlog["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True}
    panels.append(backlog)

    panels += [
        ts("① Ingest 수락 (배치/분)", "노드별 분당 수락(HTTP 202)된 배치 수. 일정한 선이 정상이며 ①②③은 같은 단위(배치/분)라 한 줄에서 비교한다. 거부(4xx·503)는 '오류' 패널.", (0, 9, 6, 6),
           [tgt(by_node(f'rate(http_server_request_duration_seconds_count{{service="ingest",http_route="/v1/batches",http_request_method="POST",http_response_status_code="202",site=~"$site"}}[{RI}]) * 60'), "{{s}}·{{node}}")],
           "suffix:/min", site_node),
        ts("② Processor 배치 (배치/분)", "노드별 분당 처리 배치(정상+중복). 일정한 선이 정상. 처리 실패는 '오류' 패널, 처리 지연은 Workload Detail.", (6, 9, 6, 6),
           [tgt(by_node(f'rate(jammy_processor_batches_total{{result=~"ok|duplicate",site=~"$site"}}[{RI}]) * 60'), "{{s}}·{{node}}")],
           "suffix:/min", site_node),
        ts("③ Archiver 보관 (배치/분)", "노드별 분당 보관한 메시지(배치) 수. 일정한 선이 정상. 실패는 '오류' 패널, Seal 건수는 '제어 흐름'.", (12, 9, 6, 6),
           [tgt(by_node(f'rate(jammy_archiver_messages_total{{site=~"$site"}}[{RI}]) * 60'), "{{s}}·{{node}}")],
           "suffix:/min", site_node),
        ts("지시 수락 결과 (건/10분)", "최근 10분 동안 dispatcher가 지시를 받아들였는지 판정한 건수: met = 기준 충족, not_met = 기준 미충족, no_data = 판정할 데이터 없음. 알람 ComplianceNotMet의 근거가 되는 시리즈(jammy_dispatcher_compliance_total)이며, not_met이 0보다 크면 그 알람이 울릴 수 있다. 지시가 없으면 0이다.", (18, 9, 6, 6),
           [tgt('sum by (result) (increase(jammy_dispatcher_compliance_total[10m]))', "{{result}}")], "short"),
    ]
    for p in panels[-4:-1]:
        p["options"]["legend"]["calcs"] = ["lastNotNull"]
    panels[-1]["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True}

    panels += [
        lines(ts("Processor 처리 지연 (5분 최대)", "수신 후 DB 반영까지 걸린 시간, 노드별. 점선: 42초 주의, 60초 위험(1분 요약 창, alert ProcessorLagHigh). 로그 축(하한 0.01s, 0값 보정)으로 평상시 값과 기준선을 함께 본다. 계속 넘으면 raw 스트림에 쌓이고 portal 분 집계가 창 단위로 밀린다.", (0, 15, 8, 8),
                 [tgt(by_node(f'max by (site, node) (max_over_time(jammy_processor_lag_seconds{{site=~"$site"}}[5m]))'), "{{s}}·{{node}}")], "s"), LAG_WARN, LAG_CRIT, log_floor=0.01),
        lines(ts("응답 지연 p95 (성공)", "성공 요청 p95 추이, 사이트·서비스별. 점선: 0.35초 주의, 0.5초 위험(alert IngestHighLatency 값, 용량 knee 미측정). 로그 축(하한 0.001s, 0값 보정)으로 평상시 값과 기준선을 함께 본다. 넘은 채 지속되면 요청이 서비스에 쌓이고 호출자 timeout·재시도로 이어진다.", (8, 15, 8, 8),
                 [tgt(short_svc_label(short_site(p95_svc_ts)), "{{s}}·{{service}}")], "s"), P95_WARN, P95_CRIT, log_floor=0.001),
    ]

    server = (f'sum by (site) ((rate({http}_count{{{sel},http_response_status_code=~"5.."}}[{RI}])) '
              f'or (rate(jammy_instruction_requests_total{{result="error",site=~"$site"}}[{RI}])) '
              f'or (rate(jammy_processor_batches_total{{result!~"ok|duplicate",site=~"$site"}}[{RI}])) '
              f'or (rate(jammy_archiver_files_total{{result!="ok",site=~"$site"}}[{RI}])) '
              f'or (rate({http}_count{{{sel}}}[{RI}]) * 0)) * 60')
    panels.append(ts(
        "오류: 서버 vs 클라이언트 (/min)", "서버 측 실패(5xx, instruction 내부 오류, processor·archiver 실패)는 빨강. 클라이언트 측 404와 그 밖의 4xx·ingest 거부는 노랑 계열이며 장애가 아니다. 빨강이 0이면 정상.",
        (16, 15, 8, 8),
        [tgt(short_site(server), "{{s}}·서버"),
         tgt(short_site(f'sum by (site, service) ((rate({http}_count{{{sel},http_response_status_code=~"5.."}}[{RI}])) '
                        f'or label_replace(rate(jammy_instruction_requests_total{{result="error",site=~"$site"}}[{RI}]), "service", "instruction", "", "") '
                        f'or label_replace(rate(jammy_processor_batches_total{{result!~"ok|duplicate",site=~"$site"}}[{RI}]), "service", "processor", "", "") '
                        f'or label_replace(rate(jammy_archiver_files_total{{result!="ok",site=~"$site"}}[{RI}]), "service", "archiver", "", "")) * 60 > 0'), "{{s}}·서버 {{service}}"),
         tgt(f'sum(rate({http}_count{{{sel},http_response_status_code="404"}}[{RI}])) * 60', "404"),
         tgt(f'sum((rate({http}_count{{{sel},http_response_status_code=~"4..",http_response_status_code!="404"}}[{RI}])) or (rate(jammy_ingest_events_total{{result=~"rejected|too_large",site=~"$site"}}[{RI}]))) * 60', "4xx·거부")],
        "suffix:/min", [color_ov("/서버/", "#E02F44"), color_ov("/^404$/", "#F2CC0C"), color_ov("/4xx/", "#FF9830")]))

    req_e = 'sum by (result) (rate(jammy_instruction_requests_total[{RI}]) * 60)'.replace("{RI}", RI)
    req = ts("지시 요청 결과 (건/분)",
             "instruction-api가 받은 지시 요청의 처리 결과, 결과별 분당 건수(데이터가 있는 결과만 선으로 그린다). accepted = 새 지시 수락, existing = 이미 받은 지시(중복), conflict = 다른 지시와 충돌, invalid = 형식·값 오류, unauthorized = 권한 없음, not_found = 대상을 찾지 못함, fenced = 이전 leader의 요청이라 거부, error = 서버 내부 오류. "
             "지금은 거의 모든 요청이 not_found로 들어오고 있다(관찰): not_found가 계속 대부분이면 요청을 보내는 쪽을 확인해 볼 만하다.",
             (19, 2, 5, 7), [tgt(f'({req_e}) and on (result) (sum by (result) (increase(jammy_instruction_requests_total[$__range])) > 0)', "{{result}}")], "suffix:/min")
    req["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True}
    panels.append(req)
    deps = [("NATS 게시", "jammy_ingest_store_duration_seconds_bucket", 'jammy_dispatcher_control_events_total{result="error"}'),
            ("PG 커밋", "jammy_processor_commit_duration_seconds_bucket", 'jammy_processor_batches_total{result!~"ok|duplicate"}'),
            ("S3 업로드", "jammy_archiver_upload_duration_seconds_bucket", 'jammy_archiver_files_total{result!="ok"}'),
            ("명령 전송", "jammy_dispatcher_dispatch_duration_seconds_bucket", 'jammy_dispatcher_sqs_total{result="error"}'),
            ("Garage API", 'api_s3_request_duration_bucket{job="garage"}', 'api_s3_error_counter{job="garage"}')]

    def dep_name(e, n):
        return f'label_replace({e}, "dep", "{n}", "", "")'

    garage_err = ('(sum(increase(api_s3_error_counter{job="garage",api_endpoint!="HeadObject"}[1h]) '
                  'or increase(api_s3_error_counter{job="garage",api_endpoint="HeadObject",status_code!="404"}[1h])) '
                  'or sum(increase(api_s3_error_counter[1h])) * 0)')
    p95 = " or ".join(dep_name(f'histogram_quantile(0.95, sum by (le) (rate({b}[1m])))', n) for n, b, _ in deps)
    errs = " or ".join(dep_name(garage_err if n == "Garage API" else f'(sum(increase({e}[1h])) or sum(increase({e.split("{")[0]}[1h])) * 0)', n) for n, _, e in deps)
    errs += ' or ' + dep_name('max(jetstream_consumer_num_redelivered{job="nats",is_consumer_leader="true",consumer_name!~"b1-.*"})', "JetStream 재전송(현재)")
    errs += ' or ' + dep_name('sum(increase(jammy_ingest_interest_check_errors_total[1h]))', "interest 확인")
    panels.append(stat(
        "의존성 지연 p95", "외부 의존성 호출 p95. 초록 0.1초 미만, 노랑 0.1초 이상, 빨강 0.5초 이상(잠정, 외부 호출 지연 일반 기준).",
        (0, 23, 6, 3), [tgt(p95, "{{dep}}", instant=True)], "s", th("green", (0.1, "yellow"), (0.5, "red")), 0,
        color_mode="value", text_mode="value_and_name", value_size=16, title_size=11, orientation="vertical"))
    panels.append(stat(
        "의존성 오류 (1h)", "최근 1시간 오류가 있는 의존성만 표시(건수). Garage API의 HeadObject 404는 정상 존재 확인이라 제외하고 5xx·기타 4xx(403 등)·timeout만 집계한다. JetStream 재전송은 현재 대기 수. 아무것도 없으면 'OK'.",
        (6, 23, 3, 3), [tgt(f"({errs}) > 0 or on () label_replace(vector(0), \"dep\", \"오류 없음\", \"\", \"\")", "{{dep}}", instant=True)],
        "none", th(OK_BG, (1, "#A87F00"), (10, "#B3212F")), 0, color_mode="background_solid", text_mode="value_and_name",
        value_size=14, title_size=10, orientation="vertical",
        mappings=[{"type": "value", "options": {"0": {"text": "OK", "color": OK_BG, "index": 0}}}]))

    # Pod anomalies only (R2): restarts in 1h > 0 (value = restarts) or not ready (value -1). One "이상 없음" row when clean.
    pod_ns = 'namespace=~"jammy|airflow-test"'
    restarts = f'sum by (site, pod) (increase(kube_pod_container_status_restarts_total{{{pod_ns},site=~"$site"}}[1h]))'
    notready = (f'(min by (site, pod) (kube_pod_container_status_ready{{{pod_ns},site=~"$site"}} '
                f'or label_replace(kube_pod_status_ready{{{pod_ns},condition="true",site=~"$site"}}, "container", "pod-ready", "", "")) == 0 '
                f'unless on (site, pod) (kube_pod_status_phase{{{pod_ns},phase="Succeeded"}} == 1))')
    anomal = f'(({restarts} > 0) or ({notready} * 0 - 1))'
    with_node = (f'label_replace({anomal} * on (site, pod) group_left (node) kube_pod_info{{{pod_ns}}}, '
                 f'"service", "$1", "pod", "jammy-platform-(.+)-[a-z0-9]+-[a-z0-9]+")')
    ok_row = f'label_replace(vector(0), "service", "이상 없음", "", "") unless on () count({anomal}) > 0'
    pods = stat(
        "Pod 이상", "이상 Pod만 타일로 표시: 장애 = not ready, 숫자 = 최근 1시간 재시작 수(1 노랑, 3 빨강). 없으면 '이상 없음 OK'. 타일을 누르면 해당 노드·서비스 상세로 이동.",
        (9, 23, 3, 3), [tgt(f'{with_node} or {ok_row}', "{{service}} {{node}}", instant=True)], "none",
        th(OK_BG, (1, "#A87F00"), (3, "#B3212F")), 0, color_mode="background_solid", text_mode="value_and_name",
        value_size=12, title_size=9, orientation="auto",
        mappings=[{"type": "value", "options": {"-1": {"text": "장애", "color": "#B3212F", "index": 0},
                                                "0": {"text": "OK", "color": OK_BG, "index": 1}}}])
    pods["fieldConfig"]["defaults"]["links"] = [detail_link("상세", "${__field.labels.node}", "${__field.labels.service}")]
    panels.append(pods)

    strip = [
        ("NATS A", 'min(gnatsd_healthz_status{job="nats",site="jammy-a"} == bool 0)'),
        ("NATS B", 'min(gnatsd_healthz_status{job="nats",site="jammy-b"} == bool 0)'),
        ("PG A", 'min(pg_up{job="postgres",site="jammy-a"})'),
        ("PG B", 'min(pg_up{job="postgres",site="jammy-b"})'),
        ("Garage", 'min(cluster_healthy{job="garage"})'),
        ("부하기", 'max(time() - jammy_solarsim_last_success_timestamp_seconds{job="solarsim"} < bool 120)'),
        ("SQS", 'max(max by (site) (jammy_dispatcher_lease_active == 1) * on (site) (1 - ((sum by (site) (rate(jammy_dispatcher_sqs_total{result="error"}[1m])) > bool 0) or on (site) (max by (site) (jammy_dispatcher_lease_active == 1) * 0))))'),
        ("경로 A", 'min(probe_success{job="blackbox_path",zone="A"})'),
        ("경로 B", 'min(probe_success{job="blackbox_path",zone="B"})'),
    ]
    panels.append(stat(
        "의존성 상태", "OK 정상, 장애, '-' 지표 없음(회색). AWS SQS는 lease를 가진 사이트 dispatcher의 최근 10분 SQS 오류 여부(사이트별 매칭)(직접 도달성 probe는 미수집). 경로 = 관측 서버에서 사이트 호스트까지 ICMP. 부하기 = 부하 발생기(solarsim).",
        (12, 23, 12, 3), [tgt(f"({e}) or vector(-1)", n, instant=True) for n, e in strip], "none", th("text"), color_mode="background_solid",
        text_mode="value_and_name", value_size=13, title_size=10, orientation="vertical",
        mappings=[{"type": "value", "options": {"1": {"text": "OK", "color": OK_BG, "index": 0},
                                                "0": {"text": "장애", "color": CRIT, "index": 1},
                                                "-1": {"text": "-", "color": "#808080", "index": 6}}},
                  {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "#808080", "index": 5}}}],
        no_value="-", overrides=[]))
    return panels


# =================================================================== Infra Optimal
HOST_KEY_NODE = 'label_replace(label_replace({e}, "host", "$1", "site", "(jammy-.*)"), "zone", "$1", "site", "jammy-(main|a)[12]?")'


def by_host(e_node, e_vm, agg):
    """One `host` key for all 14 Site A/B hosts (R3): job=node hosts use site (jammy-a1), data VMs use node (db-a1).

    Adds label `h` = "A · jammy-a1" for sorting and display. jammy-obs (the observability hub) is excluded.
    """
    hosts = (f'label_replace({agg} by (site) ({e_node}), "host", "$1", "site", "(.*)") '
             f'or label_replace({agg} by (node, site) ({e_vm}), "host", "$1", "node", "(.*)")')
    return (f'label_replace(label_replace(label_replace({hosts}, "h", "A · $1", "host", "(.*)"), '
            f'"h", "B · $1", "host", "(.*-b[12])"), "h", "B · $1", "host", "(jammy-b[12])")')


PR28_INFRA = Path(__file__).resolve().parent / "base" / "infra-optimal-pr28.json"


def moved_nats():
    """DB·NATS throughput left the overview (panel value audit); split DB and NATS into separate panels."""
    p = next(x for x in json.loads(PR28_INFRA.read_text(encoding="utf-8"))["panels"] if x["title"] == "DB·NATS 처리율 (/s)")
    for t in p["targets"]:
        e = re.sub(r"\{([^{}]*\"[^{}]*)\}", lambda m: "{" + m.group(1) + ',site=~"$site"}', t["expr"])
        t["expr"] = re.sub(r"(jammy_[a-z_]+_total)\[", lambda m: m.group(1) + '{site=~"$site"}[', e)
    db_p = copy.deepcopy(p)
    db_p["title"] = "DB 커밋 처리율 (/s)"
    db_p["targets"] = db_p["targets"][:1]
    db_p["targets"][0]["legendFormat"] = "A·db-main·커밋"
    nats_p = copy.deepcopy(p)
    nats_p["title"] = "NATS 수신 처리율 (/s)"
    nats_p["targets"] = nats_p["targets"][2:]
    nats_p["targets"][0]["expr"] = f'label_replace({nats_p["targets"][0]["expr"]}, "s", "$1", "s", "Site (.)")'
    nats_p["targets"][0]["legendFormat"] = "{{s}}·NATS 수신"
    return [db_p, nats_p]


PENDING = 'kube_pod_status_scheduled{{namespace="jammy",condition="false"{S}}} == 1'


def pending_count(S):
    return f'(count({PENDING.format(S=S)}) or vector(0))'


HISTORY = []  # node history and saturation trends, shown on Workload Detail
INFRA_TILE_EXPR = {}  # queries of the removed Infra Health tiles that Fleet Overview chips still use
MOVED_DETAIL, MOVED_DR, MOVED_INFRA, MOVED_STORAGE = [], [], [], []  # #28/deployed Infra panels that now live on Workload Detail, DR·HA, and Fleet Overview


# =================================================================== Infra Health '인프라 서비스 상태'
STANDBY_C = "#3D5A80"  # standby / waiting (same blue as DR·HA)
HC_OK, HC_WARN, HC_BAD, HC_NA = "#4E9A47", "#E0B400", "#C4162A", "#3A3D44"   # same fills as Service Health '서비스 상태'
NA = -9   # cell that does not apply to this instance (transparent '-'); a missing series is grey instead


def hc_map(*items):
    """Value mappings for one health column. items: (value | (from, to), text, colour). No data = grey '-' (never green)."""
    out = []
    for i, (v, text, color) in enumerate(items):
        if isinstance(v, tuple):
            out.append({"type": "range", "options": {"from": v[0], "to": v[1], "result": {"text": text, "color": color, "index": i}}})
        else:
            out.append({"type": "value", "options": {str(v): {"text": text, "color": color, "index": i}}})
    out.append({"type": "value", "options": {str(NA): {"text": "-", "color": "transparent", "index": len(items)}}})
    out.append({"type": "special", "options": {"match": "null", "result": {"text": "-", "color": HC_NA, "index": len(items) + 1}}})
    return out


def hc_col(name, mappings=None, thresholds=None, unit=None, decimals=None, width=None):
    props = [{"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "gradient"}}]
    if mappings:
        props.append({"id": "mappings", "value": mappings})
    if thresholds or mappings:  # a value no mapping covers is yellow, never healthy green
        props.append({"id": "thresholds", "value": thresholds or th(HC_WARN)})
    if unit:
        props.append({"id": "unit", "value": unit})
    if decimals is not None:
        props.append({"id": "decimals", "value": decimals})
    if width:
        props.append({"id": "custom.width", "value": width})
    return ov(name, props, "byName")


def hc_inst(e, label, pat="(.*)", repl="$1"):
    """Row key: copy `label` into inst and keep one series per instance."""
    return f'max by (inst) (label_replace({e}, "inst", "{repl}", "{label}", "{pat}"))'


def hc_table(title, desc, pos, cols, link, col_width=None, key_width=64):
    """cols: [(header, expr, hc_col kwargs)]. One instant query per column, outer-joined on inst."""
    refs_ = "ABCDEFGH"
    p = table(title, desc, pos, [tgt(e, "") for _, e, _ in cols], "inst", {refs_[i]: h for i, (h, _, _) in enumerate(cols)},
              overrides=[ov("inst", [{"id": "displayName", "value": "서버"}], "byName")]
              + [hc_col(h, **dict({"width": col_width}, **kw)) for h, _, kw in cols], key_width=key_width)
    p["links"] = [link]
    return p


def hc_pair(total):
    """Count 'c/k' encoded as c*10+k: green when all k are there, yellow when one is missing, red otherwise."""
    items = []
    for k in range(1, total + 1):
        for c in range(0, k + 1):
            color = HC_OK if c == k else HC_WARN if c == k - 1 and c >= 1 else HC_BAD
            items.append((c * 10 + k, f"{c}/{k}", color))
    return items



def infra_optimal():
    """PR #28 Infra Optimal (user ruling 12-10 15:4x, design §23) with the machine bars covering every host."""
    global _ids
    _ids = iter(range(100, 200))
    panels = json.loads(PR28_INFRA.read_text(encoding="utf-8"))["panels"]
    by = {p["title"]: p for p in panels}
    S = 'site=~"$site"'

    # $site filter on every selector. The blackbox probes run on the hub, so they are filtered by target path.
    for p in panels:
        for t in p["targets"]:
            e = re.sub(r"\{([^{}]*\"[^{}]*)\}",
                       lambda m: "{" + m.group(1) + "," + ('path=~"obs->(${site:raw})"' if "blackbox_path" in m.group(1) else S) + "}",
                       t["expr"])
            t["expr"] = re.sub(r"(jammy_[a-z_]+_total)\[", lambda m: m.group(1) + "{" + S + "}[", e)

    # Host bars: all hosts (15 with the hub), not the top 6; the row grows by 2 so they fit.
    node_sel, vm_sel, obs_sel = f'job="node",{S}', f'job="node_datavm",{S}', 'job="node",site="jammy-obs"'
    fs_t = 'fstype=~"ext4|xfs|btrfs"'
    mem = lambda j: f'1 - node_memory_MemAvailable_bytes{{{j}}} / node_memory_MemTotal_bytes{{{j}}}'
    fs = lambda j: f'1 - node_filesystem_avail_bytes{{{j},{fs_t}}} / node_filesystem_size_bytes{{{j},{fs_t}}}'
    # The hub belongs to neither site: shown only when both sites are selected (site=All).
    both_sel = 'and on () count(count by (site) (up{site=~"$site",site=~"jammy-a|jammy-b"})) == 2'

    def hosts(e_node, e_vm, e_obs):
        obs = f'label_replace(max by (site) ({e_obs}), "h", "관측 · obs", "", "")'
        return f'sort_desc({by_host(e_node, e_vm, "max")} or ({obs} {both_sel}))'
    cpu_avg = lambda j: f'avg by (site) (1 - rate(node_cpu_seconds_total{{{j},mode="idle"}}[{RI}]))'
    cpu_h = (f'sort_desc(label_replace(label_replace(label_replace(label_replace({cpu_avg(node_sel)}, "host", "$1", "site", "(.*)") '
             f'or label_replace(avg by (node, site) (1 - rate(node_cpu_seconds_total{{{vm_sel},mode="idle"}}[{RI}])), "host", "$1", "node", "(.*)"), '
             f'"h", "A · $1", "host", "(.*)"), "h", "B · $1", "host", "(.*-b[12])"), "h", "B · $1", "host", "(jammy-b[12])") '
             f'or (label_replace({cpu_avg(obs_sel)}, "h", "관측 · obs", "", "") {both_sel}))')
    for old, new, expr in (("머신 CPU (상위 6)", "머신 CPU", cpu_h),
                           ("머신 메모리 (상위 6)", "머신 메모리", hosts(mem(node_sel), mem(vm_sel), mem(obs_sel))),
                           ("머신 디스크 (상위 6)", "머신 디스크", hosts(fs(node_sel), fs(vm_sel), fs(obs_sel)))):
        p = by[old]
        p["title"] = new
        p["targets"][0].update({"expr": expr, "legendFormat": "{{h}}"})
        p["description"] = ("호스트 전체(A·/B· = 사이트, 관측 = 관측 서버는 사이트 All일 때만), 높은 순. 막대 끝 = 100%. "
                            "k8s 노드 app-a1은 호스트 jammy-a1 위 VM, db/js/s3-* 는 데이터 VM. 칸이 많으면 패널 안 스크롤.")
        p["options"].update({"sizing": "manual", "minVizHeight": 8, "maxVizHeight": 10, "text": {"titleSize": 11, "valueSize": 11}})
    for p in panels:
        g = p["gridPos"]
        if g["y"] == 0:
            g["h"] = 3
        elif g["y"] == 4:
            g["y"], g["h"] = 3, 9
        else:
            g["y"] += 1
            if g["y"] == 19:  # one screen: the last row gives back the unit the host row took
                g["h"] = 6
    for title, metric, wrap, desc in (
            ("앱 CPU (cores)", "container_cpu_usage_seconds_total", "rate({}[$__rate_interval])", "CPU 사용 코어"),
            ("앱 메모리", "container_memory_working_set_bytes", "{}", "working set 메모리")):
        e = (f'sum by (site, node, container) ('
             + wrap.format(f'{metric}{{{JS},container!="",container=~"$service",{S}}}') + ')')
        top = f'{e} and topk(8, {e} @ end())'
        p = by[title]
        p["title"] = f"{title} · 상위 8"
        p["targets"] = [p["targets"][0]]
        # Short legend names (matrix column names) so all 8 series fit without scrolling.
        e = f'label_replace(label_replace({top}, "n", "$1", "node", "app-(.*)"), "svc", "$1", "container", "(.*)")'
        for long, short in (("ingest-a[12]", "ingest"), ("archiver(-a[12])?", "arch"), ("processor", "proc"), ("dispatcher", "disp"),
                            ("instruction-api", "instr"), ("operator-dashboard", "dash"), ("portal-publisher", "pub"), ("portal-web", "web")):
            e = f'label_replace({e}, "svc", "{short}", "svc", "{long}")'
        p["targets"][0].update({"expr": e, "legendFormat": "{{n}} {{svc}}"})
        p["fieldConfig"]["overrides"] = []
        p["fieldConfig"]["defaults"]["color"] = {"mode": "palette-classic"}
        p["description"] = (f"노드·서비스별 {desc} 상위 8개(범위 끝 기준). 범례의 a1·a2·main = Site A 노드, b1·b2 = Site B 노드. arch = archiver, proc = processor, pub = portal-publisher, web = portal-web, instr = instruction-api, disp = dispatcher, dash = operator-dashboard. "
                            "$service에서 서비스를 고르면 그 서비스의 노드별 값.")

    for title in ("자원 효율 (사용/요청)", "JetStream 스트림 (상위 6)", "PG 연결·캐시", "저장소 용량"):
        by[title]["fieldConfig"]["defaults"]["displayName"] = "${__field.displayName}"

    # Six bars in the shorter last row: name beside the bar, not above it.
    by["저장소 용량"]["options"].update({"namePlacement": "left", "text": {"titleSize": 11, "valueSize": 11}})

    # Short names so every label and legend entry stays visible in the shorter row.
    for title in ("저장소 용량", "DB·WAL·백업 크기"):
        text = json.dumps(by[title], ensure_ascii=False).replace("Site A", "A").replace("Site B", "B").replace("Garage /data", "Garage")
        by[title].update(json.loads(text))

    # Staleness guard (review): a stopped textfile must not keep its last age.
    t = by["백업 경과"]["targets"][0]
    t["expr"] += (f' and on () (time() - max(timestamp(jammy_pgbackrest_last_success_timestamp_seconds'
                  f'{{job="node_datavm",type="all",{S}}})) < 600)')
    t["instant"], t["range"] = True, False
    d = by["백업 경과"]["fieldConfig"]["defaults"]
    d["noValue"] = "수집 없음"
    d["mappings"] = d.get("mappings", []) + [{"type": "special", "options": {"match": "null", "result": {"text": "수집 없음", "color": GREY, "index": 0}}}]
    by["백업 경과"]["description"] += " 백업 지표는 Site A에만 있다."
    for title in ("이벤트당 바이트", "효율 지표"):
        by[title]["fieldConfig"]["defaults"]["noValue"] = "데이터 없음 (Site B = DR 대기)"

    # CPU use/request: low use is over-allocation (a cost signal, blue), not a fault.
    use = by["CPU 사용/요청"]
    use["fieldConfig"]["defaults"]["thresholds"] = th(INFO_BLUE, (0.2, "green"), (0.9, "yellow"), (1.0, "red"))
    eff = by["자원 효율 (사용/요청)"]
    eff["fieldConfig"]["defaults"]["thresholds"] = copy.deepcopy(use["fieldConfig"]["defaults"]["thresholds"])
    # CPU throttling folded into the efficiency bars (limit-side risk).
    cf = f'{JS},site="jammy-a",container=~"ingest|processor|archiver",{S}'
    eff["targets"].append(tgt(f'sum by (container) (rate(container_cpu_cfs_throttled_periods_total{{{cf}}}[10m])) '
                              f'/ sum by (container) (rate(container_cpu_cfs_periods_total{{{cf}}}[10m]))',
                              "{{container}} thr", instant=True))
    eff["targets"][-1]["refId"] = "D"
    eff["fieldConfig"]["overrides"].append(ov("/ thr$/", [{"id": "thresholds", "value": th("green", (0.05, "yellow"), (0.2, "red"))}]))
    eff["description"] += " thr = CPU limit에 걸려 멈춘 구간 비율(5% 노랑, 20% 빨강)."

    # Backlog: leader-only per stream (review), warn/critical lines.
    q = by["메시지 적체"]
    lead = lambda m: (f'sum by (consumer_name) (max by (site, stream_name, consumer_name) '
                      f'(avg_over_time({m}{{job="nats",consumer_name=~"processor|archiver",{S}}}[5m])))')
    q["targets"][0]["expr"] = (f'label_replace({lead("jetstream_consumer_num_pending")} + {lead("jetstream_consumer_num_ack_pending")}, '
                               f'"s", "Site A", "", "")')
    q["targets"][0]["legendFormat"] = "{{s}} · {{consumer_name}}"
    lines(q, 100, 1000)
    q["description"] += " 점선: 100 주의(잠정), 1000 위험(alert JetStreamConsumerLagRising)."

    # Failures: a missing signal is not a green zero (review); stale WAL age is hidden.
    fail = by["실패·경과"]
    ft = fail["targets"]
    ft[0]["expr"] += f' and on () (time() - max(timestamp(pg_stat_archiver_last_archive_age{{job="postgres",{S}}})) < 300)'
    for t in ft[1:]:
        t["expr"] = t["expr"].replace(" or vector(0)", "")
    fail["fieldConfig"]["defaults"]["noValue"] = "수집 중단"
    # Design §23: the deployed #28 look; only what the user asked for changes.
    by = {p["title"]: p for p in panels}
    place = lambda p, x, y, w, h: p.update(gridPos={"x": x, "y": y, "w": w, "h": h}) or p
    MOVED_DETAIL[:] = [by[t] for t in ("앱 CPU (cores) · 상위 8", "앱 메모리 · 상위 8", "자원 효율 (사용/요청)")]
    MOVED_DR[:] = [by[t] for t in ("효율 지표", "경로 상태")]
    keep = []

    def compact_host(expr):
        return f'label_replace({expr}, "h", "${{1}}·${{2}}", "h", "(A|B|관측) · (.*)")'

    def cur(m):  # last value within a day, so an idle or silent series keeps its row
        return f'last_over_time({m}[1d])'
    for title, x in (("머신 CPU", 0), ("머신 메모리", 4)):
        p = place(by[title], x, 0, 4, 7)
        p["options"].update({"sizing": "manual", "minVizHeight": 26, "maxVizHeight": 26,
                             "text": {"titleSize": 11, "valueSize": 11}})
        keep.append(p)

    stream_sel = 'job="nats",site=~"jammy-a|jammy-b",stream_name!~".*test.*|.*bench.*"'
    stream_used = f'max by (site, stream_name) (jetstream_stream_total_bytes{{{stream_sel}}})'
    stream_limit = f'(max by (site, stream_name) (jetstream_stream_limit_bytes{{{stream_sel}}}) > 0)'
    used = f'({stream_used} / {stream_limit})'
    top_streams = f'({used}) and on (site, stream_name) topk(8, max_over_time(({used})[$__range:1m] @ end()))'
    streams = f'label_replace({site(top_streams)}, "s", "$1", "s", "Site (.)")'
    streams = f'label_replace({streams}, "stream_name", "q-$1", "stream_name", "quarantine-(.*)")'
    streams = f'label_replace({streams}, "stream_name", "ctl-$1", "stream_name", "control-jammy-(.*)")'
    js = lines(ts("JetStream 스트림", "사이트·스트림별 replica exporter 최대 크기 ÷ jetstream_stream_limit_bytes 한도(상위 8개). "
                  "70% 주의·85% 위험은 디스크 사용률 관례. 로그 축(하한 0.1%, 0값 보정). "
                  "가득 참 ETA는 (한도 - 현재 크기) ÷ 6시간 증가율로 추정할 수 있으며(예: raw-a1/a2 6 GiB, control 1 GiB), "
                  "한도에 도달한 스트림은 설정 정책(discard/limits)에 따라 오래된 메시지를 폐기하거나 신규 게재를 차단한다. q-는 quarantine-, ctl-은 control-jammy-.",
                  (0, 7, 4, 7), [tgt(streams, "{{s}}·{{stream_name}}")], "percentunit", decimals=1),
               0.7, 0.85, log_floor=0.001)
    js["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "dashed"}
    js["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True}
    js["id"] = next(_ids)
    keep.append(js)

    def risk(i, title, desc, pos, targets, unit, warn, crit, symlog=True, log_floor=None):
        p = ts(title, desc, pos, targets, unit)
        lines(p, warn, crit, log_floor=log_floor)
        if log_floor is None:
            p["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = warn * 0.25
        p["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "dashed"}
        if symlog and log_floor is None:  # small values stay readable and the danger line stays on screen
            c = p["fieldConfig"]["defaults"]["custom"]
            c["scaleDistribution"] = {"type": "symlog", "log": 10, "linearThreshold": 1}
        p["fieldConfig"]["defaults"]["color"] = {"mode": "palette-classic"}
        p["options"]["legend"] = {"displayMode": "table", "placement": "right", "showLegend": True, "calcs": ["lastNotNull", "max"]}
        p["id"] = i
        return p

    def net_rate(direction, kind, selector, win=RI):
        return f'rate(node_network_{direction}_{kind}_total{{{selector}}}[{win}])'

    def directions(kind, selector, win=RI):
        rx, tx = [net_rate(d, kind, selector, win) for d in ("receive", "transmit")]
        return f'({rx} or label_replace({tx}, "direction", "tx", "", ""))'

    # bond0 already includes its members and VLAN traffic. Grafana uses one series
    # per host, taking the busier direction, so full-duplex traffic is not added.
    net_sel = 'job="node",site=~"jammy-(main|[ab][12])"'
    physical = f'{net_sel},device=~"eno1|enp2s0|enx.*"'
    bond = f'{net_sel},device="bond0"'
    active = f'max by (site) (node_bonding_active{{{net_sel},master="bond0"}})'
    bond_speed = f'(node_network_speed_bytes{{{bond}}} * on (site) group_left() ({active} > 0))'
    solo_speed = f'(node_network_speed_bytes{{{physical}}} unless on (site) node_network_speed_bytes{{{bond}}})'
    links = net_sel + ',device=~"eno1|enp2s0|enx.*|bond0"'
    saturation = f'{directions("bytes", links)} / on (site, device) group_left() ({bond_speed} or {solo_speed})'
    # Keep the device counters once per standalone NIC or bond master. Only
    # bond0's RX drops are excluded: they include frames discarded on the standby path.
    standalone = physical + ',site!~"jammy-(main|a[12])"'
    error_rates = [net_rate("receive", "drop", physical)]
    error_rates += [net_rate(direction, kind, standalone)
                    for direction, kind in (("receive", "errs"), ("transmit", "errs"), ("transmit", "drop"))]
    error_rates += [net_rate(direction, kind, bond)
                    for direction, kind in (("receive", "errs"), ("transmit", "errs"), ("transmit", "drop"))]
    errors = "sum(" + " or ".join(
        f'label_replace({rate}, "counter", "{idx}", "", "")' for idx, rate in enumerate(error_rates)
    ) + ")"
    net = risk(133, "대역폭 포화", "호스트별 가장 바쁜 NIC 방향 ÷ 링크 속도. bond0는 활성 링크 수를 곱해 한 링크가 내려가면 "
               "한도가 절반으로 줄어든다. VLAN·슬레이브 중복 제외. VM 링크 속도 미수집. 점선 56%·80%는 §24 "
               "잠정 운영선(주의는 위험의 70%). 로그 축(하한 0.01%, 0값 보정)으로 평상시 값과 기준선을 함께 본다. 지속하면 NIC 큐에 쌓여 ingest·복제가 지연된다.",
               (12, 12, 12, 4), [tgt(compact_host(by_host(saturation, 'vector(0) < 0', "max")), "{{h}}")],
               "percentunit", .56, .8, symlog=False, log_floor=0.0001)
    rx_site = f'clamp_min(sum by (s) (label_replace(label_replace(rate(node_network_receive_bytes_total{{{links}}}[$__rate_interval]), "s", "A", "site", "jammy-(main|a1|a2)"), "s", "B", "site", "jammy-b[12]")), 10000)'
    tx_site = f'clamp_min(sum by (s) (label_replace(label_replace(rate(node_network_transmit_bytes_total{{{links}}}[$__rate_interval]), "s", "A", "site", "jammy-(main|a1|a2)"), "s", "B", "site", "jammy-b[12]")), 10000)'
    net_tp = ts("네트워크 처리량", "물리 NIC·bond 기준 사이트별 수신(실선)·송신(점선) 처리량(로그 축, 하한 10 KB/s). "
                "점선 = 1GbE 링크 125 MB/s(위험)와 70% 87.5 MB/s(주의). 호스트별 링크 한도 대비 포화율은 위 '대역폭 포화' 패널에 있다.",
                (12, 16, 12, 5),
                [tgt(rx_site, "{{s}}·rx"), tgt(tx_site, "{{s}}·tx")], "Bps")
    net_tp["id"] = 144
    net_tp["fieldConfig"]["defaults"].update({
        "min": 10000,
        "thresholds": th("transparent", (87500000, "#E0B400"), (125000000, "#C4162A")),
    })
    net_tp["fieldConfig"]["defaults"]["custom"].update({
        "fillOpacity": 0,
        "lineWidth": 2,
        "scaleDistribution": {"type": "log", "log": 10},
        "axisSoftMax": 150000000,
        "thresholdsStyle": {"mode": "dashed+area"},
    })
    net_tp["fieldConfig"]["overrides"] = [
        ov("/^A/", [{"id": "color", "value": {"mode": "fixed", "fixedColor": "#3274D9"}}]),
        ov("/^B/", [{"id": "color", "value": {"mode": "fixed", "fixedColor": "#A352CC"}}]),
        ov("/tx$/", [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 6]}}]),
    ]
    net_tp["options"]["legend"] = {"displayMode": "table", "placement": "right", "showLegend": True,
                                   "calcs": ["lastNotNull", "max"]}
    net_tp["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True,
                                   "calcs": ["lastNotNull", "max"]}
    nic_errors = ts("NIC 오류·드롭 (/s)", "링크 저하의 선행 신호인 오류·드롭률 합. 정상 0. "
                    "bond0 수신 drop은 대기 링크의 정상 폐기 프레임을 포함해 제외한다. bond0 오류·송신 drop과 "
                    "물리 NIC 수신 drop, 독립 NIC 오류·송신 drop은 중복 없이 집계한다.",
                    (0, 0, 8, 6), [tgt(errors, "오류·드롭")], "suffix: /s", legend=False)
    nic_errors["fieldConfig"]["defaults"]["min"] = 0
    nic_errors["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = 1
    retrans_expr = '(rate(node_netstat_Tcp_RetransSegs{%s}[15m]) / rate(node_netstat_Tcp_OutSegs{%s}[15m])) and (rate(node_netstat_Tcp_OutSegs{%s}[15m]) >= 20)'
    retrans_all = by_host(retrans_expr % (net_sel, net_sel, net_sel),
                          retrans_expr % ('job="node_datavm",site=~"jammy-a|jammy-b"', 'job="node_datavm",site=~"jammy-a|jammy-b"', 'job="node_datavm",site=~"jammy-a|jammy-b"'),
                          "max")
    retrans_top = f'({retrans_all}) and on (h) topk(4, max_over_time(({retrans_all})[$__range:1m] @ end()))'
    tcp_retrans = ts("TCP 재전송률 (15분, %) · 잠정", "호스트·데이터 VM별 TCP 세그먼트 재전송 비율(15분, 상위 4). "
                     "분모가 작은 유휴 호스트의 1~2패킷 노이즈를 거르기 위해 최근 24시간 실측(유휴 호스트 중앙값 2.7~4.2/s, 데이터 VM 최소 25.2/s)에 따라 "
                     "OutSegs ≥ 20/s일 때만 계산한다. 점선 1% 주의·2% 위험은 잠정(일반 운영 경험치, 이 배치 실측 아님). 로그 축(하한 0.01%, 0값 보정)으로 평상시 값과 기준선을 함께 본다.",
                     (6, 22, 6, 4), [tgt(compact_host(retrans_top), "{{h}}")], "percentunit", decimals=2)
    lines(tcp_retrans, 0.01, 0.02, softmax=False, log_floor=0.0001)
    tcp_retrans["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "dashed"}
    tcp_retrans["options"]["legend"] = {"showLegend": True, "displayMode": "list", "placement": "bottom"}
    wg_sel = f'{net_sel},device="wg2"'
    wg = ts("사이트 간 경로 · wg2", "wg2 인터페이스별 수신·송신 중 큰 값. 터널 자체의 용량 한도는 미측정.",
            (0, 22, 6, 4), [tgt(compact_host(by_host(directions("bytes", wg_sel), 'vector(0) < 0', "max")), "{{h}}")], "Bps")
    wg["options"]["legend"] = {"showLegend": True, "displayMode": "list", "placement": "bottom"}

    inflow_rate = f'sum(max by (stream_name) (rate(jetstream_stream_last_seq{{job="nats",site="jammy-a",stream_name=~"raw-.*"}}[{RI}])))'
    back = ts("메시지 적체 (건)",
              "consumer별 대기·처리 중 메시지와 A→B source lag(건, symlog 축). "
              "점선: 현재 유입 속도 기준 42초분(주의)·60초분(위험, 설계 §16·alert ProcessorLagHigh). "
              "평상시 0~수십 건이 정상이며, 점선에 가까워지면 해소가 밀리고 있다는 뜻이다.",
              (12, 21, 12, 5),
              [tgt('sum(max by (stream_name, consumer_name) (jetstream_consumer_num_pending{job="nats",stream_name=~"raw-.*",consumer_name="processor"}))', "processor 대기"),
               tgt('sum(max by (stream_name, consumer_name) (jetstream_consumer_num_ack_pending{job="nats",stream_name=~"raw-.*",consumer_name="processor"}))', "processor 처리 중"),
               tgt('sum(max by (stream_name, consumer_name) (jetstream_consumer_num_pending{job="nats",stream_name=~"raw-.*",consumer_name="archiver"}))', "archiver 대기"),
               tgt('sum(max by (stream_name, consumer_name) (jetstream_consumer_num_ack_pending{job="nats",stream_name=~"raw-.*",consumer_name="archiver"}))', "archiver 처리 중"),
               tgt('sum(max by (stream_name) (jetstream_stream_source_lag{job="nats"}))', "A→B 지연"),
               tgt(f'42 * {inflow_rate}', "주의 (42초분)"),
               tgt(f'60 * {inflow_rate}', "위험 (60초분)")], "short")
    back["id"] = 134
    back["fieldConfig"]["defaults"]["custom"].update({
        "scaleDistribution": {"type": "symlog", "log": 10, "linearThreshold": 1},
        "axisSoftMin": 0,
        "thresholdsStyle": {"mode": "off"},
    })
    back["fieldConfig"]["overrides"] = [
        ov("주의 (42초분)", [{"id": "color", "value": {"mode": "fixed", "fixedColor": "#E0B400"}},
                             {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 6]}},
                             {"id": "custom.hideFrom", "value": {"legend": True, "tooltip": False, "viz": False}}], "byName"),
        ov("위험 (60초분)", [{"id": "color", "value": {"mode": "fixed", "fixedColor": "#C4162A"}},
                             {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 6]}},
                             {"id": "custom.hideFrom", "value": {"legend": True, "tooltip": False, "viz": False}}], "byName"),
    ]
    back["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True, "calcs": []}

    # DB·WAL·backup sizes: the trend, and a table with growth per day and backup age.
    wal_max = 'max(pg_settings_max_wal_size_bytes{job="postgres"} and on (site, db_node) pg_replication_is_replica{job="postgres"} == 0)'
    sizes = [("DB", 'pg_database_size_bytes{job="postgres",datname="jammy",site="%s"}'),
             ("WAL", 'pg_wal_size_bytes{job="postgres",site="%s"}')]
    rows = [(f"{x} · {n}", f'max({m % site})', f'max(deriv({m % site}[1d])) * 86400', None)
            for n, m in sizes for site, x in (("jammy-a", "A"), ("jammy-b", "B"))]
    bk = 'jammy_pgbackrest_%s{job="node_datavm",type="%s"}'
    for kind in ("full", "diff"):
        m = bk % ("last_backup_repo_size_bytes", kind)
        rows.append((f"A · 백업 {kind}", f'max({m})', f'max(deriv({m}[1d])) * 86400',
                     f'time() - max({bk % ("last_success_timestamp_seconds", kind)})'))
    wal_lines = (("주의 · WAL", 1.4, WARN), ("위험 · WAL", 2, CRIT))
    trend_db = ts("DB·WAL·백업 크기", "DB·WAL·백업 추이. 위험선은 현재 primary max_wal_size의 2배(§23.2 잠정), "
                  "주의선은 위험의 70%. 아카이브·복제가 밀리면 pg_wal이 디스크 공간을 소진한다.",
                  (0, 25, 8, 7), [tgt(e, n) for n, e, _, _ in rows]
                  + [tgt(f'{factor} * {wal_max}', n) for n, factor, _ in wal_lines], "bytes")
    trend_db["fieldConfig"]["overrides"] = [
        ov(n, [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}},
               {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 6]}},
                                               {"id": "custom.hideFrom", "value": {"legend": True, "tooltip": False, "viz": False}}], "byName")
        for n, _, color in wal_lines]
    named = lambda e, n: f'label_replace({e}, "item", "{n}", "", "")'
    pick = {(r[0].split(" · ")[1], r[0].split(" · ")[0]): r for r in rows}
    col = lambda site, k: " or ".join(named(r[k], item) for (item, x), r in pick.items() if x == site and r[k])
    tab_db = table("DB·WAL·백업 증가", "현재 크기, 최근 1일 기울기로 본 하루 증가량, 마지막 성공 백업 이후 시간(full 8일·diff 26시간 노랑). 백업 지표는 Site A에만 있다. '-' = 해당 없음 또는 수집 없음.",
                   (8, 25, 8, 7), [tgt(col("A", 1)), tgt(col("A", 2)), tgt(col("B", 1)), tgt(col("B", 2)), tgt(col("A", 3))],
                   "item", {"A": "A 크기", "B": "A 증가/일", "C": "B 크기", "D": "B 증가/일", "E": "백업 경과"},
                   unit="bytes", decimals=0,
                   overrides=[ov("item", [{"id": "displayName", "value": "항목"}], "byName")]
                   + [ov(n, [cell("auto")], "byName") for n in ("A 크기", "A 증가/일", "B 크기", "B 증가/일")]
                   + [ov("백업 경과", [{"id": "unit", "value": "s"}, {"id": "thresholds", "value": TH_CELL_LOW(26 * 3600, 8 * 86400)}], "byName")],
                   sort=("항목", False), key_width=72, widths={n: 72 for n in ("A 크기", "A 증가/일", "B 크기", "B 증가/일", "백업 경과")})
    tab_db["id"] = 136

    MOVED_DR.extend((trend_db, tab_db))

    cache = place(by["PG 연결·캐시"], 8, 7, 4, 4)
    for target in cache["targets"]:
        expr = site(target["expr"].replace("by (db_node)", "by (site, db_node)"))
        target["expr"] = f'label_replace({expr}, "s", "$1", "s", "Site (.)")'
        target["legendFormat"] = "{{s}}·" + target["legendFormat"]
    cache["options"].update({"sizing": "manual", "minVizHeight": 14, "maxVizHeight": 16, "namePlacement": "left",
                             "text": {"titleSize": 11, "valueSize": 10}})
    cache_hit = copy.deepcopy(cache)
    cache_hit["id"] = 141
    cache_hit["title"] = "PG 캐시 적중"
    cache_hit["description"] = "DB별 버퍼 캐시 적중률. 낮아지면 디스크 읽기가 늘 수 있다. 색상은 기존 Infra 기준(90%·95%)을 따른다."
    cache_hit["fieldConfig"]["defaults"]["thresholds"] = cache_hit["fieldConfig"]["overrides"][0]["properties"][0]["value"]
    place(cache_hit, 8, 14, 4, 4)
    cache_hit["targets"] = cache_hit["targets"][1:]
    cache["title"] = "PG 연결 사용률"
    cache["description"] = "DB별 현재 연결 수 ÷ max_connections. 100%에서 새 연결이 대기하거나 거절될 수 있어 기존 Infra의 70% 주의·90% 위험을 표시한다."
    cache["targets"] = cache["targets"][:1]
    for panel in (cache, cache_hit):
        panel["fieldConfig"]["overrides"] = []
        panel["options"].update({"minVizHeight": 14, "maxVizHeight": 16, "text": {"titleSize": 11, "valueSize": 11}})
        for target in panel["targets"]:
            target["legendFormat"] = "{{s}}·{{db_node}}"
    place(cache, 4, 14, 4, 4)
    eff_infra = copy.deepcopy(MOVED_DR[0])
    for t, lbl in zip(eff_infra["targets"], ("ev/CPU초", "수신 압축", "PQ 압축")):
        t["expr"] = t["expr"].replace("${site:raw}", SITE_ALL_RE).replace("$site", SITE_ALL_RE).replace("[10m]", "[1m]").replace(f"[{RI}]", "[1m]")
        t["legendFormat"] = lbl
    eff_infra["id"], eff_infra["gridPos"] = 145, dict(x=9, y=18, w=3, h=4)
    eff_infra["options"]["text"].update({"titleSize": 10, "valueSize": 14})
    temp_raw = 'max by (site) (node_hwmon_temp_celsius{chip="platform_coretemp_0"})'
    temp_expr = ('sort_desc(label_replace(label_replace(label_replace('
                 f'{temp_raw}, "h", "A·$1", "site", "(jammy-(?:main|a[12]))"), '
                 '"h", "B·$1", "site", "(jammy-b[12])"), '
                 '"h", "관측·obs", "site", "jammy-obs"))')
    cpu_temp = bars("CPU 온도", "호스트별 CPU 패키지 온도(°C, hwmon platform_coretemp_0, 높은 순; VM은 센서 없음). "
                    "하드웨어 한도(hwmon): 주의 80°C(node_hwmon_temp_max_celsius 최솟값: jammy-main 80°C, 나머지 100°C), "
                    "위험 100°C(node_hwmon_temp_crit_celsius). 상위 6개 표시.",
                    (0, 14, 4, 8), [tgt(temp_expr, "{{h}}")],
                    "celsius", th("green", (80, "yellow"), (100, "red")), 0, vmax=100)
    cpu_temp["options"].update({"minVizHeight": 26, "maxVizHeight": 28, "text": {"titleSize": 10, "valueSize": 10}})
    cpu_temp["id"] = 146
    keep += [net, net_tp, back, cache, cache_hit, wg, tcp_retrans, eff_infra, cpu_temp]
    node, vm = f'job="node",{S}', f'job="node_datavm",{S}'
    both = f'job=~"node|node_datavm",{S}'
    fs_t = 'fstype=~"ext4|xfs|btrfs"'
    nic = 'device=~"en.*|wl.*|eth.*"'
    cpu = lambda j: f'1 - rate(node_cpu_seconds_total{{{j},mode="idle"}}[{RI}])'
    mem = lambda j: f'1 - node_memory_MemAvailable_bytes{{{j}}} / node_memory_MemTotal_bytes{{{j}}}'
    fs = lambda j: f'1 - node_filesystem_avail_bytes{{{j},{fs_t}}} / node_filesystem_size_bytes{{{j},{fs_t}}}'

    def host(f, agg):
        return by_host(f(node), f(vm), agg)

    def top(e, n=6):
        return f'({e}) and topk({n}, ({e}) @ end())'

    zone = lambda e: f'label_replace(label_replace({e}, "h", "A · $1", "node", "(.*)"), "h", "B · $1", "node", "(.*-b[12])")'
    gone = lambda j, by_: f'(max by ({by_}) (last_over_time(up{{{j}}}[1d])) unless max by ({by_}) (up{{{j}}} == 1)) * 0 + 2'
    down_hosts = by_host(gone(node + ',site!="jammy-obs"', "site"), gone(vm, "node, site"), "max")
    k3s_down = zone(f'max by (node) (kube_node_status_condition{{condition="Ready",status="true",{S}}} == 0) * 0 + 2')
    obs_down = f'label_replace({gone(obs_sel, "site")}, "h", "관측 · obs", "", "") {both_sel}'
    k3s = {"머신 CPU": zone(f'sum by (node) (rate(container_cpu_usage_seconds_total{{id="/",{S}}}[{RI}])) / sum by (node) (kube_node_status_allocatable{{resource="cpu",{S}}})'),
           "머신 메모리": zone(f'sum by (node) (container_memory_working_set_bytes{{id="/",{S}}}) / sum by (node) (kube_node_status_allocatable{{resource="memory",{S}}})')}
    for title in ("머신 CPU", "머신 메모리"):
        p = by[title]
        t = p["targets"][0]
        values = t["expr"].removeprefix("sort_desc(").removesuffix(")")
        rows = f'({down_hosts}) or on (h) {k3s_down} or on (h) ({obs_down}) or on (h) ({values}) or on (h) {k3s[title]}'
        t["expr"] = f'sort_desc({compact_host(rows)})'
        if title == "머신 CPU":
            t["expr"] = t["expr"].replace(f"[{RI}]", "[1m]")
        d = p["fieldConfig"]["defaults"]
        d["min"], d["max"] = 0, 1
        d["mappings"] = [{"type": "value", "options": {"2": {"text": "DOWN", "color": "red", "index": 0}}}]
        p["description"] += " app-*·cp-*는 k3s VM. 빨간 DOWN이 맨 위에 표시된다."

    def named_disk(expr, name):
        return f'label_replace({expr}, "h", "{name}", "", "")'

    disks = []
    garage = 'job="node_datavm",node="s3-main",mountpoint="/data"'
    disks.append(("A · s3-main·/data", f'max(node_filesystem_size_bytes{{{garage}}} - node_filesystem_avail_bytes{{{garage}}})',
                  f'max(node_filesystem_size_bytes{{{garage}}})',
                  f'-max(deriv(node_filesystem_avail_bytes{{{garage}}}[6h]))'))
    for site_name, prefix in (("jammy-a", "A"), ("jammy-b", "B")):
        sel = f'job="kubelet",namespace="monitoring",persistentvolumeclaim="vm-data",site="{site_name}"'
        used = f'kubelet_volume_stats_used_bytes{{{sel}}}'
        # Use the faster of the short and long growth rates on the same PVC.
        growth = f'max(label_replace(deriv({used}[6h]), "window", "6h", "", "") or deriv({used}[3d]))'
        disks.append((f"{prefix} · vm-data", f'max({used})',
                      f'max(kubelet_volume_stats_capacity_bytes{{{sel}}})', growth))

    named_usage = " or ".join(named_disk(f'{used} / {cap}', name) for name, used, cap, _ in disks)
    named_eta = " or ".join(named_disk(f'clamp_min(({cap} - {used}) / (({growth}) > 0), 0) or ({used} * 0 - 1)', name)
                            for name, used, cap, growth in disks)
    fs_main = 'mountpoint!="/data"'
    fs_usage = lambda sel: f'1 - node_filesystem_avail_bytes{{{sel},{fs_t},{fs_main}}} / node_filesystem_size_bytes{{{sel},{fs_t},{fs_main}}}'
    def fs_eta(sel):
        match = f'{{{sel},{fs_t},{fs_main}}}'
        return f'clamp_min(node_filesystem_avail_bytes{match} / ((-deriv(node_filesystem_avail_bytes{match}[6h])) > 0), 0)'

    host_eta = by_host(fs_eta(node), fs_eta(vm), "min")
    obs_eta = f'label_replace(min({fs_eta(obs_sel)}), "h", "관측 · obs", "", "") {both_sel}'
    k3s_root = 'job="cadvisor",id="/",device="/dev/vda1"'
    root_used = f'max by (node) (container_fs_usage_bytes{{{k3s_root}}})'
    root_size = f'max by (node) (container_fs_limit_bytes{{{k3s_root}}})'
    root_growth = f'max by (node) (deriv(container_fs_usage_bytes{{{k3s_root}}}[6h]))'
    root_eta = zone(f'clamp_min(({root_size} - {root_used}) / ({root_growth} > 0), 0)')
    fs_values = f'({hosts(fs_usage(node), fs_usage(vm), fs_usage(obs_sel))}) or on (h) {zone(f"{root_used} / {root_size}")}'
    down = f'({down_hosts}) or on (h) {k3s_down} or on (h) ({obs_down})'
    usage = f'({down}) or on (h) ({fs_values} or {named_usage})'
    growing = f'({named_eta}) or ({host_eta}) or ({obs_eta}) or ({root_eta})'
    # Keep ETA as metadata for the hover title of the bar's data link.
    named_order = " or ".join(named_disk(f"vector({130 + 10 * n})", name)
                              for n, (name, _, _, _) in enumerate(disks))
    disk_rows = f"""WITH (
        usage = ({usage}),
        down = ({down}),
        eta = ({growing}),
        named_order = ({named_order}),
        rank = ((down * 0 + 400)
            or on (h) (300 - round((eta >= 0 <= 259200) / 86400))
            or on (h) (named_order and on (h) usage)
            or on (h) round(100 * usage)),
        forecast = (round((eta >= 0 < 365 * 86400) / 86400, 0.1) unless on (h) down),
        caption = (label_replace(count_values by (h) ("days", forecast), "estimate", "${{1}}일", "days", "(.*)")
            or on (h) label_replace(((eta >= 365 * 86400) unless on (h) down), "estimate", "1년+", "", "")
            or on (h) label_replace(usage, "estimate", "예측 없음", "", "")),
        ranked = ((usage + on (h) group_left(estimate) (caption * 0))
            + on (h) group_left(order) (count_values by (h) ("order", rank) * 0))
    )
    sort_by_label_numeric_desc(
        {compact_host("ranked")},
        "order"
    )
    """
    disk = bars("머신 디스크", "DOWN 먼저, 72시간 이내 가득 찰 디스크와 서비스 볼륨을 우선한다. 막대는 사용률, "
                "막대에 마우스를 올리면 가득 참 예상(현재 여유 ÷ 증가율)을 볼 수 있다. "
                "A/B monitoring vm-data는 6시간·3일 선형 회귀 중 더 큰 양의 증가율을 사용하고(local-path 특성상 노드 전체 디스크 용량을 기준으로 보고), 나머지는 6시간을 사용한다. "
                "72시간과 24시간은 §16 잠정 운영 대응 창이다.",
                (8, 0, 4, 7), [tgt(usage, "{{h}}")],
                "percentunit", th("green"), 1, vmax=1)
    disk["targets"][0]["expr"] = disk_rows
    disk["fieldConfig"]["defaults"]["mappings"] = [
        {"type": "value", "options": {"2": {"text": "DOWN", "color": "red", "index": 0}}}]
    disk["options"].update({"minVizHeight": 26, "maxVizHeight": 26, "text": {"titleSize": 11, "valueSize": 11}})
    disk["id"] = by["머신 디스크"]["id"]
    disk["fieldConfig"]["defaults"]["links"] = [{
        "title": "가득 참 · ${__field.labels.estimate}",
        "url": "/d/jammy-infra-optimal?${__url_time_range}&viewPanel=" + str(disk["id"]),
    }]
    keep.append(disk)

    io_sel = 'job="node_datavm",node=~"js-.*|db-.*|s3-main",device!~"loop.*|dm.*|sr.*"'
    busiest = zone(f'max by (node) (rate(node_disk_io_time_seconds_total{{{io_sel},site="jammy-a"}}[{RI}]))')
    io_a = f'({busiest}) and on (h) topk(2, max_over_time(({busiest})[$__range:1m] @ end()))'
    io_b = f'label_replace(max by (node) (rate(node_disk_io_time_seconds_total{{{io_sel},site="jammy-b"}}[{RI}])), "h", "B · $1", "node", "(.*)")'
    completed = " + ".join(f'rate(node_disk_{kind}_completed_total{{{io_sel}}}[{RI}])'
                           for kind in ("reads", "writes"))
    service_time = " + ".join(f'rate(node_disk_{kind}_time_seconds_total{{{io_sel}}}[{RI}])'
                              for kind in ("read", "write"))
    await_ms = f'1000 * ({service_time}) / (({completed}) > 0)'
    # Retain one device per storage workload to keep the overview within the
    # eight-series display budget. Choose by peak await in the visible range.
    await_device = []
    for site_name, pattern in (("jammy-a", "js-.*"), ("jammy-b", "js-.*"), ("jammy-a", "db-.*"),
                               ("jammy-b", "db-.*"), ("jammy-a", "s3-main")):
        query = await_ms.replace('node=~"js-.*|db-.*|s3-main"', f'site="{site_name}",node=~"{pattern}"')
        per_device = f'max by (node, device) ({query})'
        await_device.append(zone(f'({per_device}) and topk(1, max_over_time(({per_device})[$__range:1m] @ end()))'))
    io = risk(138, "디스크 IO busy", "장치별 5분 busy 비율 중 노드 최대(A 상위 2대, B의 DB·JetStream). "
              "56%·80% 점선은 §24 잠정 운영선. 로그 축(하한 0.1%, 0값 보정)으로 평상시 값과 기준선을 함께 본다. 포화가 지속하면 JetStream fsync, PG WAL, Garage 쓰기가 밀린다.",
              (12, 0, 12, 4), [tgt(compact_host(f'({io_b}) or on (h) ({io_a})'), "{{h}}")],
              "percentunit", .56, .8, symlog=False, log_floor=0.001)
    await_panel = ts("디스크 IO 지연 (await)", "장치별 5분 읽기·쓰기 소요 시간 변화율 ÷ 완료 건수 변화율. "
                     "사이트·워크로드별 표시 구간 최대 await 장치를 한 개 표시한다. 완료율 0이면 값이 없다. "
                     "이 배치에서의 await 한계는 미측정이다.",
                     (12, 4, 12, 4),
                     [tgt(compact_host(" or ".join(f"({e})" for e in await_device)), "{{h}}·{{device}}")], "ms")
    await_panel["id"] = 142
    await_panel["fieldConfig"]["defaults"]["min"] = 0
    await_panel["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = 25
    await_panel["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True}

    psi_sel = 'job="node_datavm",node=~"js-.*|db-.*|s3-main"'
    def pressure(kind, scope):
        return zone(f'max by (node) (rate(node_pressure_memory_{kind}_seconds_total{{{psi_sel},site=~"{scope}"}}[{RI}]))')
    psi_a = pressure("stalled", "jammy-a")
    chosen = f'topk(2, max_over_time(({psi_a})[$__range:1m] @ end()))'
    psi = f'(({psi_a}) and on (h) {chosen}) or {pressure("stalled", "jammy-b")}'
    memory = ts("메모리 압박 (PSI full)", "메모리 때문에 작업 전체가 동시에 멈춘 시간 비율(5분). "
                "A 상위 2대와 B DB·JetStream. §24에 따라 full > 0이 지속되면 메모리 회수가 작업을 지연시키는 신호다(1% 주의·5% 위험, 로그 축 하한 0.01%·0값 보정).",
                (12, 8, 12, 4), [tgt(compact_host(psi), "{{h}}")], "percentunit", decimals=3)
    memory["options"]["legend"] = {"displayMode": "table", "placement": "right", "showLegend": True,
                                   "calcs": ["lastNotNull", "max"]}
    lines(memory, 0.01, 0.05, log_floor=0.0001)
    memory["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "dashed"}
    # A pod ranks by its closest container limit. Exclude partial limits:
    # a pod with an unlimited container has no complete limit-based reading.
    container_key = "site, namespace, pod, container"
    pod_key = "site, namespace, pod"
    pod_selector = 'namespace!="",site=~"jammy-a|jammy-b"'
    limits = (f'(max by ({container_key}) '
              f'(kube_pod_container_resource_limits{{{pod_selector},resource="memory"}}) > 0)')
    working_set = (f'max by ({container_key}) (container_memory_working_set_bytes'
                   f'{{job="cadvisor",{pod_selector},container!="",container!="POD"}})')
    pod_containers = f'max by ({container_key}) (kube_pod_container_info{{{pod_selector}}})'
    running = f'max by ({pod_key}) (kube_pod_status_phase{{{pod_selector},phase="Running"}} == 1)'
    missing = f'({pod_containers} unless on ({container_key}) {limits})'
    pod_info = f'max by (site, namespace, pod, node) (kube_pod_info{{{pod_selector},node!=""}})'

    def pod_label_expr(metric_expr):
        joined = f'({metric_expr}) * on ({pod_key}) group_left (node) {pod_info}'
        p = (f'label_replace(label_replace({site(joined)}, "prefix", "$1", "s", "Site (.)"), '
             f'"workload", "$1", "pod", "(?:jammy-platform-)?(.*)")')
        p = f'label_replace({p}, "workload", "instr-api$1", "workload", "instruction-api(.*)")'
        p = f'label_replace({p}, "workload", "op-dash$1", "workload", "operator-dashboard(.*)")'
        p = f'label_replace({p}, "workload", "pg$1", "workload", "postgres-exporter(.*)")'
        p = f'label_replace({p}, "workload", "dag-proc$1", "workload", "airflow-b1-dag-processor(.*)")'
        p = f'label_replace({p}, "workload", "$1", "workload", "(.*)-[a-z0-9]{{6,10}}-[a-z0-9]{{5}}")'
        p = f'label_replace({p}, "workload", "alloy", "workload", "alloy-logs-[a-z0-9]{{5}}")'
        p = f'label_replace({p}, "workload", "pub-$1", "workload", "portal-publisher-(.*)")'
        p = f'label_replace({p}, "ns", "mon:", "namespace", "monitoring")'
        p = f'label_replace({p}, "ns", "ks:", "namespace", "kube-system")'
        p = f'label_replace({p}, "ns", "af:", "namespace", "airflow-test")'
        p = f'label_replace({p}, "ns", "", "ns", "^$")'
        p = f'label_join({p}, "nw", "", "ns", "workload")'
        return f'label_join({p}, "h", "·", "prefix", "node", "nw")'

    pod_ratio = (f'(max by ({pod_key}) ({working_set} / {limits}) and on ({pod_key}) ({running})) '
                 f'unless on ({pod_key}) ({missing})')
    limit_panel = bars("Pod 메모리 ÷ limit", "모든 namespace의 Running Pod에서 컨테이너별 working set ÷ memory limit 중 최대. "
                       "양수 한도가 없는 컨테이너가 있는 Pod는 제외한다. 커널·k8s의 100% 한도에서 OOM 위험이 커져 "
                       "80% 주의·90% 위험으로 앞서 표시한다. 이름 형식: <site>·<node>·[ns:]<workload>.",
                       (4, 7, 4, 7), [tgt(pod_label_expr(pod_ratio), "{{h}}")],
                       "percentunit", th("green", (0.8, "yellow"), (0.9, "red")), 1, vmax=1)
    limit_panel["options"].update({"minVizHeight": 26, "maxVizHeight": 26, "text": {"titleSize": 10, "valueSize": 10}})
    limit_panel["id"] = 109
    thr_sel = 'job="cadvisor",namespace=~"jammy|airflow-test",site=~"jammy-a|jammy-b",container!="",container!="POD"'
    pod_thr = (f'max by ({pod_key}) ('
               f'rate(container_cpu_cfs_throttled_periods_total{{{thr_sel}}}[1m]) / '
               f'rate(container_cpu_cfs_periods_total{{{thr_sel}}}[1m])) and on ({pod_key}) ({running})')
    thr_panel = bars("Pod CPU throttling", "서비스 namespace(jammy·airflow-test)의 Running Pod에서 1분 CFS throttled periods ÷ periods 최대. "
                     "monitoring Pod(postgres-exporter·alloy)는 CPU limit이 아주 작고(0.25·0.1) 스크랩 버스트 때문에 평균 사용률 1~3%에서도 "
                     "20%+ throttling이 보여 서비스 위험이 아니므로 제외한다. 10% 주의(잠정)·25% 위험(잠정, 설계 §16). 이름 형식: <site>·<node>·[ns:]<workload>.",
                     (8, 7, 4, 7), [tgt(pod_label_expr(pod_thr), "{{h}}")],
                     "percentunit", th("green", (0.1, "yellow"), (0.25, "red")), 1, vmax=1)
    thr_panel["options"].update({"minVizHeight": 26, "maxVizHeight": 26, "text": {"titleSize": 10, "valueSize": 10}})
    thr_panel["id"] = 143
    # Start from the deployed 10-panel Infra layout (blind-review winner) and add JetStream lines, CPU 온도.
    place(cpu_temp, 0, 7, 4, 6)
    place(net_tp, 12, 0, 6, 7)
    place(back, 4, 7, 7, 6)
    js["title"] = "JetStream 스트림 (%)"
    js["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True}
    place(js, 11, 7, 7, 6)
    js["fieldConfig"]["defaults"]["max"] = 1  # keep the 70% and 85% lines on screen on the log axis

    # 저장소 용량 · 가득 참까지: stores and JetStream streams in one table, soonest full first.
    NO_GROWTH = "1e15"  # sentinel above any real ETA so that 'no growth' sorts last
    item = lambda e, name: f'max by (item) (label_replace({e}, "item", "{name}", "", ""))'
    store_rows = []
    pretty = {"A · s3-main·/data": "Garage 객체 저장소 (s3-main)", "A · vm-data": "A 모니터링 데이터 (vm-data)",
              "B · vm-data": "B 모니터링 데이터 (vm-data)"}
    for name, used, cap, growth in disks:
        store_rows.append((pretty[name], used, cap, growth))
    for s_name, sj in (("A", "jammy-a"), ("B", "jammy-b")):
        js_sel = f'job="nats",site="{sj}"'
        store_rows.append((f"{s_name} JetStream 전체 저장소", f'max(last_over_time(jetstream_server_total_message_bytes{{{js_sel}}}[1d]))',
                           f'max(last_over_time(jetstream_server_max_storage{{{js_sel}}}[1d]))',
                           f'max(deriv(jetstream_server_total_message_bytes{{{js_sel}}}[6h]))'))
    col_use = [item(f'({u}) / ({c})', n) for n, u, c, g in store_rows]
    col_day = [item(f'clamp_min(({g}) * 86400, 0)', n) for n, u, c, g in store_rows]
    col_eta = [item(f'clamp_min((({c}) - ({u})) / (({g}) > 0), 0) or (({u}) * 0 + {NO_GROWTH})', n) for n, u, c, g in store_rows]
    for s_name, sj in (("A", "jammy-a"), ("B", "jammy-b")):
        sel = f'job="nats",site="{sj}",stream_name!~".*test.*|.*bench.*"'
        used_s = f'max by (stream_name) (last_over_time(jetstream_stream_total_bytes{{{sel}}}[1d]))'
        lim_s = f'(max by (stream_name) (last_over_time(jetstream_stream_limit_bytes{{{sel}}}[1d])) > 0)'
        grow_s = f'max by (stream_name) (deriv(jetstream_stream_total_bytes{{{sel}}}[6h]))'
        nonempty = f'and on (stream_name) ({used_s} > 0)'
        pick_s = lambda e: f'max by (item) (label_replace(({e}) {nonempty}, "item", "{s_name} 스트림 ${{1}}", "stream_name", "(.*)"))'
        col_use.append(pick_s(f'{used_s} / {lim_s}'))
        col_day.append(pick_s(f'clamp_min({grow_s} * 86400, 0) and on (stream_name) {lim_s}'))
        col_eta.append(pick_s(f'clamp_min(({lim_s} - {used_s}) / ({grow_s} > 0), 0) or on (stream_name) ({lim_s} * 0 + {NO_GROWTH})'))
    TH_FULL = th("#C4162A", (86400, "#E0B400"), (259200, "#24452F"))
    storage_all = table(
        "저장소 용량 · 가득 참까지",
        "저장소별 사용률(한도 대비)과 하루 증가량, 지금 속도로 계속 늘면 가득 찰 때까지 남은 시간. 가득 찰 날이 가까운 순으로 정렬한다. "
        "사용률 70% 노랑·85% 빨강, 가득 참까지 72시간 미만 노랑·24시간 미만 빨강(잠정, §16). '증가 없음' = 최근 6시간 늘지 않음, '1년+' = 1년 넘게 여유. "
        "스트림 행은 한도가 있고 비어 있지 않은 JetStream 스트림만(A·B 사이트별), '-' = 해당 없음. "
        "vm-data PVC는 local-path 특성상 노드 전체 디스크 용량을 기준으로 보고한다.",
        (0, 13, 8, 8), [tgt(" or ".join(col_use)), tgt(" or ".join(col_day)), tgt(" or ".join(col_eta))],
        "item", {"A": "사용률/한도 대비", "B": "증가 /일", "C": "가득 참까지"}, unit="bytes",
        overrides=[ov("item", [{"id": "displayName", "value": "저장소"}], "byName"),
                   ov("사용률/한도 대비", [{"id": "unit", "value": "percentunit"}, {"id": "decimals", "value": 1},
                                      {"id": "thresholds", "value": th("#24452F", (0.7, "#E0B400"), (0.85, "#C4162A"))}], "byName"),
                   ov("증가 /일", [cell("auto"), {"id": "decimals", "value": 1}], "byName"),
                   ov("가득 참까지", [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0}, {"id": "thresholds", "value": TH_FULL},
                                  {"id": "mappings", "value": [
                                      {"type": "range", "options": {"from": 1e15, "to": 1e18, "result": {"text": "증가 없음", "color": "#24452F", "index": 0}}},
                                      {"type": "range", "options": {"from": 31536000, "to": 1e15, "result": {"text": "1년+", "color": "#24452F", "index": 1}}}]}], "byName")],
        sort=("가득 참까지", False), key_width=270, widths={"사용률/한도 대비": 120, "증가 /일": 90, "가득 참까지": 110})
    storage_all["id"] = next(_ids)

    # 백업·WAL 보관 상태: one row per stanza+repo and per DB node; colour only on risk.
    bkr = lambda m: f'max by (stanza, repo) ({m})'
    lab = lambda e: f'max by (item) (label_join({e}, "item", " · repo", "stanza", "repo"))'
    last_ok = bkr("jammy_pgbackrest_repo_last_success_timestamp_seconds")
    wal_item = lambda e: f'max by (item) (label_replace({e}, "item", "WAL 아카이브 · $1", "db_node", "(.*)"))'
    arch_age = 'max by (db_node) (pg_stat_archiver_last_archive_age{job="postgres"})'
    arch_fail = 'max by (db_node) (round(increase(pg_stat_archiver_failed_count{job="postgres"}[24h])))'
    RISK = "#C4162A"
    backup_wal = table(
        "백업·WAL 보관 상태",
        "백업 행(스탠자·repo별): 마지막 성공 이후 시간, 26시간 기한까지 남은 시간(0 미만이면 기한 초과), repo 상태. "
        "WAL 아카이브 행(DB 노드별): 마지막 아카이브 경과와 최근 24시간 실패 횟수. 색은 위험일 때만 칠한다: 마지막 성공 25시간 초과(기한까지 1시간 미만, 노랑)·26시간 초과(빨강), repo 이상, "
        "아카이브 경과 10분 초과, 실패 1회 이상(빨강). 아무 색이 없으면 할 일 없음. '-' = 해당 없음(복제 DB는 아카이브하지 않음).",
        (0, 13, 12, 8),
        [tgt(lab(f'(time() - {last_ok}) / 3600')), tgt(lab(f'(26 * 3600 - (time() - {last_ok})) / 3600')),
         tgt(lab(bkr("jammy_pgbackrest_repo_ok"))), tgt(wal_item(arch_age)), tgt(wal_item(arch_fail))],
        "item", {"A": "마지막 성공", "B": "26h 기한까지", "C": "repo", "D": "마지막 아카이브", "E": "24h 실패"},
        overrides=[ov("item", [{"id": "displayName", "value": "대상"}], "byName"),
                   ov("마지막 성공", [cell("auto"), {"id": "unit", "value": "h"}, {"id": "decimals", "value": 1}], "byName"),
                   ov("26h 기한까지", [cell("color-background"), {"id": "unit", "value": "h"}, {"id": "decimals", "value": 1},
                                    {"id": "thresholds", "value": th(RISK, (0, "#A87F00"), (1, "transparent"))}], "byName"),
                   ov("repo", [cell("color-background"), {"id": "thresholds", "value": th(RISK, (1, "transparent"))},
                               {"id": "mappings", "value": [{"type": "value", "options": {
                                   "1": {"text": "OK", "color": "transparent", "index": 0},
                                   "0": {"text": "이상", "color": RISK, "index": 1}}}]}], "byName"),
                   ov("마지막 아카이브", [cell("color-background"), {"id": "unit", "value": "s"}, {"id": "decimals", "value": 0},
                                    {"id": "thresholds", "value": th("transparent", (600, RISK))}], "byName"),
                   ov("24h 실패", [cell("color-background"), {"id": "unit", "value": "none"}, {"id": "decimals", "value": 0},
                                 {"id": "thresholds", "value": th("transparent", (1, RISK))}], "byName")],
        sort=("대상", False), key_width=215, widths={"마지막 성공": 90, "26h 기한까지": 100, "repo": 60, "마지막 아카이브": 110, "24h 실패": 80})
    backup_wal["id"] = next(_ids)

    # PG 복제 지연: replay backlog per standby as seen by the primary (0 = caught up).
    MIB = 1048576
    repl = 'max by (application_name) (pg_stat_replication_pg_wal_lsn_diff{job="postgres"})'
    standbys = (("db_a1", "db-a1 (A 동기)"), ("db_a2", "db-a2 (A 동기)"), ("db_b2", "db-b2 (B 비동기)"))
    for app, name in standbys:
        repl = f'label_replace({repl}, "n", "{name}", "application_name", "{app}")'
    gone_marks = [tgt(f'label_replace(vector({100 * MIB}) unless on () pg_stat_replication_pg_wal_lsn_diff{{job="postgres",application_name="{app}",state="streaming"}}, '
                f'"n", "{name} 끊김", "", "")', "{{n}}") for app, name in standbys]
    replay_infra = ts("PG 복제 지연 (standby별 미반영 WAL)",
                      "primary가 보는 standby별 아직 반영하지 못한 WAL 양(현재 LSN - replay LSN, 바이트). 0이면 따라잡은 상태다. "
                      "알림 기준: ReplicaBReplayBacklogHigh는 16 MiB 초과(B 비동기), 64 MiB 넘으면 위험(잠정). 평소 값이 0에 가까워 기준선은 그리지 않았고, 값이 커지면 축이 함께 늘어난다(기본 축 1 MiB). "
                      "쓰기가 없어도 늘지 않아 유휴 때 오경보가 없다. standby가 streaming 상태가 아니면(행이 사라지면) 빨간 점 '끊김'이 찍히고 선은 끊긴다.",
                      (12, 13, 12, 8), [tgt(repl, "{{n}}")] + gone_marks, "bytes")
    replay_infra["fieldConfig"]["defaults"]["custom"]["spanNulls"] = False
    replay_infra["fieldConfig"]["defaults"]["min"] = 0
    replay_infra["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = MIB  # normal values stay low, a spike grows the axis
    replay_infra["fieldConfig"]["overrides"] = [ov("/끊김$/", [{"id": "custom.drawStyle", "value": "points"},
                                                           {"id": "custom.pointSize", "value": 8},
                                                           {"id": "custom.showPoints", "value": "always"},
                                                           {"id": "color", "value": {"mode": "fixed", "fixedColor": "#C4162A"}}])]
    replay_infra["id"] = next(_ids)

    # 물리 NIC 링크 사용률: per physical port and direction as % of negotiated speed (bond0 left out: its members are listed).
    nic_dev = 'job="node",layer="host",device=~"eno1|enp2s0|enx[0-9a-f]{12}"'
    nic_speed = f'(node_network_speed_bytes{{{nic_dev}}} > 0)'
    nic_pct = lambda d: f'100 * rate(node_network_{d}_bytes_total{{{nic_dev}}}[1m]) / on (site, device) group_left () {nic_speed}'
    nic_expr = (f'label_join(label_join(label_set({nic_pct("receive")}, "direction", "RX") '
                f'or label_set({nic_pct("transmit")}, "direction", "TX"), "port", " ", "site", "device"), "n", " ", "port", "direction")')
    nic_util = ts("물리 NIC 링크 사용률 (포트별 RX/TX)",
                  "물리 포트(eno1·enp2s0·USB NIC)별 수신(RX)·송신(TX) 처리량 ÷ 협상 링크 속도(1분 평균, 0~100%). 70% 주의·85% 위험(잠정). "
                  "사이트 합계에 가려진 포트별 여유를 본다. 지속해서 오르면 그 노드의 JetStream leader 배치를 확인해 몰려 있으면 분산한다. "
                  "bond0는 멤버 포트와 중복이라 뺐다. 순간 burst와 손실(drop)은 이 패널이 보여주지 않는다.",
                  (18, 0, 6, 7), [tgt(nic_expr, "{{n}}")], "percent")
    lines(nic_util, 70, 85, softmax=False)
    nic_util["fieldConfig"]["defaults"].update({"min": 0, "max": 100})
    nic_util["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "dashed"}
    nic_util["options"]["legend"] = {"displayMode": "table", "placement": "bottom", "showLegend": True,
                                     "calcs": ["lastNotNull", "max"], "sortBy": "Max", "sortDesc": True}
    nic_util["id"] = next(_ids)

    # app VM CPU 대기 (PSI): share of the last minute in which runnable tasks waited for a CPU.
    cpu_psi = ts("app VM CPU 대기 (PSI)",
                 "app VM별로 최근 1분 중 실행 가능한 작업이 CPU를 기다린 시간의 비율(%). 15% 주의·25% 위험(잠정, 관측한 3시간 기준선 7~9% 위의 운영 초깃값). "
                 "'머신 CPU'의 평균 사용률에 가려지는 CPU 대기, 예를 들어 WireGuard 복호화로 생기는 대기를 잡는다. 오르면 부하 증가를 멈추고 해당 VM의 ingest 배치와 WireGuard 부하를 확인한다.",
                 (18, 7, 6, 6),
                 [tgt('label_replace(label_replace(max by (site, node) (100 * rate(container_pressure_cpu_waiting_seconds_total{job="cadvisor",id="/",node=~"app-.+"}[1m])), '
                      '"s", "A", "site", "jammy-a"), "s", "B", "site", "jammy-b")', "{{s}}·{{node}}")], "percent")
    lines(cpu_psi, 15, 25, softmax=False)
    cpu_psi["fieldConfig"]["defaults"].update({"min": 0})
    cpu_psi["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = 30
    cpu_psi["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "dashed"}
    cpu_psi["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True}
    cpu_psi["id"] = next(_ids)

    # The top status tiles were removed (the 인프라 서비스 상태 tables and the Fleet Overview chips cover them). Fleet Overview
    # still reads two of their queries, so keep those here.
    soonest = f'bottomk(1, {" or ".join(col_eta)})'
    INFRA_TILE_EXPR["가장 빨리 차는 저장소"] = soonest
    INFRA_TILE_EXPR["백업 경과"] = 'max(time() - max by (stanza, repo) (jammy_pgbackrest_repo_last_success_timestamp_seconds)) / 3600'


    # Moved panels go to Workload Detail '7. 인프라 상세' (never squashed on Infra Health); storage_all moves to Fleet Overview.
    MOVED_INFRA[:] = [copy.deepcopy(p) for p in (limit_panel, thr_panel, eff_infra, io, await_panel, memory, net, tcp_retrans, wg)]
    MOVED_STORAGE[:] = [copy.deepcopy(storage_all)]

    # ---- 인프라 서비스 상태: one row per NATS / Garage / PostgreSQL instance, one coloured cell per health fact.
    in_ = lambda e: hc_inst(e, "nats_server")
    id_ = lambda e: hc_inst(e, "db_node")
    na = lambda e: f"{e} * 0 + {NA}"
    ok_bad = lambda ok_t, bad_t: [(1, ok_t, HC_OK), (0, bad_t, HC_BAD)]
    NOTE = (" 칸 색: 초록 = 정상, 노랑 = 일부만 이상, 빨강 = 실패, 회색 '-' = 지표가 없음(없으면 초록이 아니다), 투명 '-' = 이 서버에 해당 없음. "
            "앱 pod 상태는 Service Health에서, 모든 구성요소의 가동·중단만 따로 보려면 Fleet Components(구성요소 생존) 대시보드에서 본다. 백업 경과는 아래 '백업·WAL 보관 상태' 표.")
    leader_v = in_('gnatsd_varz_jetstream_meta_leader{job="nats"}')
    leader_b1 = in_('jetstream_stream_source_lag{job="nats",is_meta_leader="true"}') + " * 0 + 1"
    size_na = na(in_('up{job="nats",nats_server="js-b1"}'))
    mirror_na = na(in_('up{job="nats",nats_server!="js-b1"}'))
    nats_cluster = in_('gnatsd_varz_jetstream_meta_cluster_size{job="nats"}')
    mirror = ('max by (source_name) (last_over_time(jetstream_stream_source_lag{site="jammy-b",is_stream_leader="true",'
              'source_name=~"control-jammy-a|evt-(instruction|sequence|status)"}[2m]))')
    t_nats = hc_table(
        "인프라 서비스 상태 · NATS",
        "행 = NATS JetStream 서버(js-main·js-a1·js-a2 = Site A, js-b1 = Site B). 가동 = 수집 대상이 응답함. 서버 점검 = NATS 자체 점검(healthz) 통과, 실패는 빨강. "
        "메타 리더 = JetStream 클러스터가 리더를 알고 있음, 없으면 빨강(js-b1은 자기 domain의 리더). 클러스터 = 클러스터 크기, Site A는 3대가 정상이고 2대면 노랑, 1대 이하 빨강(js-b1은 별도 domain이라 해당 없음). "
        "미러 지연 = js-b1이 A보다 뒤처진 메시지 수(4개 미러 중 최대), 100건 노랑·1000건 빨강(Fleet Overview 'NATS 미러'와 같은 기준), 4개가 다 안 보이면 회색." + NOTE,
        (0, 3, 8, 6),
        [("가동", in_('up{job="nats"}'), {"mappings": hc_map(*ok_bad("정상", "중단"))}),
         ("서버 점검", in_('gnatsd_healthz_status{job="nats"}'), {"mappings": hc_map((0, "정상", HC_OK), ((1, 1e9), "실패", HC_BAD))}),
         ("메타 리더", f'{leader_v} or {leader_b1}',
          {"mappings": hc_map((1, "있음", HC_OK), (0, "없음", HC_BAD))}),
         ("클러스터", f'{nats_cluster} or {size_na}',
          {"mappings": hc_map((3, "3/3", HC_OK), (2, "2/3", HC_WARN), ((0, 1), "1/3 이하", HC_BAD), ((4, 99), "3대 초과", HC_WARN))}),
         ("미러 지연", f'label_replace(max({mirror}) and on () (count({mirror}) == 4), "inst", "js-b1", "", "") or {mirror_na}',
          {"thresholds": th(HC_OK, (100, HC_WARN), (1000, HC_BAD)), "unit": "suffix:건", "decimals": 0, "mappings": hc_map()})],
        uid_link("NATS JetStream 상세", "jammy-nats"), col_width=76)
    g_ = lambda e: hc_inst(e, "target")
    t_garage = hc_table(
        "인프라 서비스 상태 · Garage",
        "행 = S3 저장소 Garage(s3-main). 가동 = 수집 대상이 응답함. 클러스터 = Garage 자체 클러스터 정상 여부(이상이면 빨강). 연결 노드 = 연결된 노드 / 알려진 노드, 하나 빠지면 노랑·둘 이상 빠지면 빨강. "
        "quorum = 모든 파티션이 quorum을 가짐, 모자란 파티션이 있으면 빨강(그 데이터를 못 읽거나 못 쓴다). 재동기화 오류 = 재동기화에 실패한 블록 수, 1개 이상이면 노랑." + NOTE,
        (8, 3, 7, 6),
        [("가동", g_('up{job="garage"}'), {"mappings": hc_map(*ok_bad("정상", "중단"))}),
         ("클러스터", g_('cluster_healthy{job="garage"}'), {"mappings": hc_map((1, "정상", HC_OK), (0, "이상", HC_BAD))}),
         ("연결 노드", g_('cluster_connected_nodes{job="garage"} * 10 + cluster_known_nodes{job="garage"}'), {"mappings": hc_map(*hc_pair(9))}),
         ("quorum", g_('cluster_partitions_quorum{job="garage"} / cluster_partitions{job="garage"}'),
          {"mappings": hc_map((1, "정상", HC_OK), ((0, 0.9999), "부족", HC_BAD))}),
         ("재동기화 오류", g_('block_resync_errored_blocks{job="garage"}'),
          {"thresholds": th(HC_OK, (1, HC_WARN)), "decimals": 0, "mappings": hc_map(), "width": 100})],
        uid_link("Observability Hub", "jammy-obs-hub"), col_width=70)
    role_pri = id_('pg_replication_is_replica{job="postgres",db_node="db-main"}')
    role_stby = id_('pg_replication_is_replica{job="postgres",db_node!="db-main"}')
    slot_row = lambda e: hc_inst(e, "slot_name", "db_(.*)", "db-$1")
    pri_na = na(id_('up{job="postgres",db_node="db-main"}'))
    lag = hc_inst('max by (application_name) (pg_stat_replication_pg_wal_lsn_diff{job="postgres",state="streaming"})', "application_name", "db_(.*)", "db-$1")
    stby_up = id_('up{job="postgres",db_node=~"db-a1|db-a2|db-b2"}')
    gone = (f'({stby_up} * 0 - 1) unless on (inst) {lag} '
            f'and on () (max(pg_up{{job="postgres",db_node="db-main"}}) == 1)')
    slot_b2 = 'pg_replication_slots_slot_is_active{job="postgres",slot_name="db_b2"}'
    slots = (f'{slot_row(slot_b2 + " + 2 * (" + slot_b2 + " == bool 0)")} or '
             + slot_row('pg_replication_slots_slot_is_active{job="postgres",slot_name!="db_b2"}'))
    wal = lambda st, extra="": slot_row(f'pg_replication_slots_wal_status{{job="postgres",wal_status{st}}} == 1') + extra
    wal_expr = (wal('="reserved"') + " or " + wal('="extended"', " * 0 + 2") + " or " + wal('=~"unreserved|lost"', " * 0"))
    t_db = hc_table(
        "인프라 서비스 상태 · DB",
        "행 = PostgreSQL(db-main = primary, db-a1·db-a2 = Site A 동기 standby, db-b2 = Site B 비동기 standby). 가동 = DB 접속 가능(pg_up). "
        "역할 = primary / standby, 평소 역할과 다르면(승격·강등) 노랑. 복제 지연 = primary가 보는 standby의 미반영 WAL 양, 1 MiB 넘으면 노랑·64 MiB 넘으면 빨강, "
        "standby가 streaming이 아니면 빨강 '끊김'(primary 지표가 없으면 회색). 슬롯 활성 = primary의 복제 슬롯이 standby에 붙어 있음, 끊기면 빨강(db-b2는 DR 복제본이라 노랑, alert ReplicationSlotInactive와 같은 대상). "
        "WAL = 슬롯이 붙잡는 WAL 상태, reserved·extended는 정상이고 unreserved·lost는 빨강(WAL이 지워져 standby를 다시 만들어야 할 수 있다). primary 행의 복제 지연·슬롯·WAL은 해당 없음." + NOTE,
        (15, 3, 9, 6),
        [("가동", id_('pg_up{job="postgres"}') + " or " + id_('up{job="postgres"}') + " * 0", {"mappings": hc_map(*ok_bad("정상", "중단"))}),
         ("역할", f'11 * {role_pri} or 10 - 9 * {role_stby}',
          {"mappings": hc_map((0, "primary", HC_OK), (1, "standby", HC_OK), (10, "primary", HC_WARN), (11, "standby", HC_WARN))}),
         ("복제 지연", f'{lag} or {gone} or {pri_na}', {"thresholds": th(HC_OK, (MIB, HC_WARN), (64 * MIB, HC_BAD)), "unit": "bytes", "mappings": hc_map((-1, "끊김", HC_BAD))}),
         ("슬롯 활성", f'{slots} or {pri_na}', {"mappings": hc_map((1, "활성", HC_OK), (0, "끊김", HC_BAD), (2, "끊김", HC_WARN))}),
         ("WAL", f'{wal_expr} or {pri_na}', {"mappings": hc_map((1, "reserved", HC_OK), (2, "extended", HC_OK), (0, "위험", HC_BAD))})],
        uid_link("PostgreSQL 상세", "jammy-postgres"), col_width=76)

    # ---- 인프라 서비스 상태 · AWS 연결·lease: one row per node that runs a dispatcher or ingest pod.
    nd_ = lambda e: hc_inst(e, "node")
    DISP_LEASE = "jammy_dispatcher_lease_active"
    holders = f"sum({DISP_LEASE})"
    # Handover between two dispatchers leaves ~1 minute with no holder: red only when none held it for 2 minutes.
    no_holder = f"(max_over_time({holders}[2m:15s]) == bool 0)"
    split = f"(min_over_time({holders}[1m:15s]) > bool 1)"
    lease_row = nd_(DISP_LEASE)
    lease_cell = f'{lease_row} + on () group_left () (2 * {no_holder}) + {lease_row} * on () group_left () (3 * {split})'
    no_lease_metric = f'label_replace(vector(-1), "inst", "dispatcher", "", "") and on () (absent({DISP_LEASE}) == 1)'
    sqs_inc = lambda sel, w: f'sum by (node) (increase(jammy_dispatcher_sqs_total{{result{sel}}}[{w}]))'
    # 4 = error in the last 15 minutes, 2 = error in the last hour, 1 = expired or invalid in the last hour (summed)
    sqs_err, sqs_bad = '="error"', '=~"expired|invalid"'
    sqs_state = nd_(f'4 * ({sqs_inc(sqs_err, "15m")} > bool 0) + 2 * ({sqs_inc(sqs_err, "1h")} > bool 0) '
                    f'+ ({sqs_inc(sqs_bad, "1h")} > bool 0)')
    sqs_done = nd_(sqs_inc('=~"inserted|duplicate|conflict"', "1h"))
    gate = nd_('sum by (node) (increase(jammy_ingest_lease_gate_rejected_total[15m]))')
    # Nodes without an ingest pod show a transparent '-'; if the gate metric is gone everywhere, grey '-' (never a green 0).
    gate_na = (f"{nd_(f'{DISP_LEASE} unless on (node) jammy_ingest_lease_gate_rejected_total')} * 0 + {NA} "
               f"+ on () group_left () (8 * (absent(jammy_ingest_lease_gate_rejected_total) or vector(0)))")
    t_aws = hc_table(
        "인프라 서비스 상태 · AWS 연결·lease",
        "행 = dispatcher 또는 ingest pod가 있는 노드. 리스 보유 = 이 노드의 dispatcher가 site lease(DynamoDB에 저장)를 쥐고 있음(초록), 쥐고 있지 않은 대기 dispatcher는 남색 '대기'(정상). "
        "어느 노드도 2분 넘게 쥐지 않으면 모든 행이 빨강 '없음', 두 노드 이상이 동시에 쥐면(split brain) 보유한 행이 빨강 '중복'. 리스를 쥐고 있다 = 쥔 노드가 AWS(DynamoDB)에 주기적으로 갱신 요청을 보내 성공하고 있다는 간접 증거다. "
        "SQS 상태 = 최근 SQS 처리 결과: 정상(초록), 만료·무효 1건 이상 노랑, 1시간 안에 오류가 있었으면 노랑 '오류', 최근 15분에도 오류가 있으면 빨강 '오류 중'. SQS 처리 = 1시간 동안 처리한 지시 수(inserted·duplicate·conflict). "
        "lease 차단 = 최근 15분 ingest가 lease가 없어서 거절한 요청 수, 1건이라도 있으면 빨강(그 ingest가 쓰기를 거부하고 있다. 해당 없는 노드는 투명 '-'). 지표가 없으면 회색 '-'. "
        "이 표가 증명하는 것: 리스 갱신이 성공한 노드, dispatcher의 SQS 수신 결과, ingest의 lease 차단. 증명하지 않는 것: AWS 도달성 자체(DynamoDB·SQS 직접 probe 지표는 없다), 리스 만료 시각·epoch. "
        "앱 pod 상태와 제어 이벤트 적체는 Service Health에서, 단순 가동·중단은 Fleet Components에서 본다.",
        (0, 0, 5, 7),
        [("리스 보유", f'{lease_cell} or {no_lease_metric}',
          {"mappings": hc_map((1, "보유", HC_OK), (0, "대기", STANDBY_C), (2, "없음", HC_BAD), (4, "중복", HC_BAD), (-1, "지표 없음", HC_NA))}),
         ("SQS 상태", sqs_state,
          {"mappings": hc_map((0, "정상", HC_OK), (1, "만료·무효", HC_WARN), ((2, 3), "오류", HC_WARN), ((4, 7), "오류 중", HC_BAD))}),
         ("SQS 처리", sqs_done, {"thresholds": th(HC_OK), "unit": "suffix:건", "decimals": 0, "mappings": hc_map()}),
         ("lease 차단", f'{gate} or {gate_na}',
          {"thresholds": th(HC_OK, (1, HC_BAD)), "unit": "suffix:건", "decimals": 0, "mappings": hc_map((-1, "-", HC_NA))})],
        uid_link("Service Health", SV_UID), col_width=84, key_width=80)

    panels = [by["머신 CPU"], by["머신 메모리"], disk, net_tp, nic_util, back, js, cpu_psi, backup_wal, cpu_temp, replay_infra]
    for p in panels:
        p["gridPos"]["y"] += 8  # base chart rows start at y 0/7/13 -> 8/15/21
    # One screen (1920x1080): the 인프라 서비스 상태 tables take the top 7 rows (4 instances + header), the chart rows are 7/6/6.
    for t_, (x_, w_) in zip((t_nats, t_garage, t_db, t_aws), ((0, 6), (6, 6), (12, 6), (18, 6))):
        t_["gridPos"] = {"x": x_, "y": 0, "w": w_, "h": 7}
    for p in panels:
        g = p["gridPos"]
        g["y"] = {8: 7, 15: 14, 21: 20}[g["y"]]
        g["h"] = 7 if g["y"] == 7 else 6
    spread_nodes = ("app-main", "app-a1", "app-a2", "app-b1", "app-b2")
    spread_deps = "jammy-platform-(dispatcher|instruction-api|operator-dashboard|portal-publisher|portal-web|processor)|nats-exporter|postgres-exporter"
    spread_targets = [
        tgt(
            f'count by (sd) (label_join(label_replace((label_replace(kube_pod_info{{namespace=~"jammy|monitoring",created_by_kind="ReplicaSet",node="{n}"}} and on (site, namespace, pod, uid) (kube_pod_status_ready{{namespace=~"jammy|monitoring",condition="true"}} == 1), "replicaset", "$1", "created_by_name", "(.+)") * on (site, namespace, replicaset) group_left (owner_name) max by (site, namespace, replicaset, owner_name) (kube_replicaset_owner{{namespace=~"jammy|monitoring",owner_kind="Deployment",owner_name=~"{spread_deps}"}})), "d", "$1", "owner_name", "(?:jammy-platform-)?(.*)"), "sd", " · ", "site", "d"))'
        )
        for n in spread_nodes
    ]
    spread_tbl = table(
        "복제본 분산 (호스트당 Pod 수)",
        "jammy·exporter 다중 복제본 Deployment의 호스트별 Ready Pod 수. 한 노드에 몰려 있으면 ReplicasStackedOnOneHost가 발생한다.",
        (0, 26, 24, 8),
        spread_targets,
        "sd",
        {chr(65 + i): n for i, n in enumerate(spread_nodes)},
        unit="none",
        thresholds=th("transparent"),
        decimals=0,
        overrides=[ov("sd", [{"id": "displayName", "value": "배포"}], "byName")],
        key_width=240,
    )
    panels = [t_nats, t_garage, t_db, t_aws] + panels + [spread_tbl]
    seen, next_pid = set(), 1000
    for p in panels:
        while p["id"] in seen:
            p["id"] = next_pid
            next_pid += 1
        seen.add(p["id"])
    def trend(title, desc, pos, targets, unit, warn=None, table_legend=False):
        p = ts(title, desc, pos, targets, unit)
        p["fieldConfig"]["defaults"]["custom"].update({"lineWidth": 2, "fillOpacity": 0})
        p["options"]["legend"] = ({"displayMode": "table", "placement": "right", "showLegend": True, "calcs": ["lastNotNull", "max"]}
                                  if table_legend else {"displayMode": "list", "placement": "bottom", "showLegend": True})
        if warn:
            d = p["fieldConfig"]["defaults"]
            d["thresholds"] = th("transparent", (warn, "#E0B400"))
            d["custom"]["thresholdsStyle"] = {"mode": "dashed"}
            d["custom"]["axisSoftMax"] = warn * 0.25
        return p

    req = lambda r, by_: (f'sum by ({by_}) (kube_pod_container_resource_requests{{resource="{r}",node=~"app-.*",{S}}} and on (site, pod) '
                          f'(kube_pod_status_phase{{phase="Running",{S}}} == 1)) / sum by ({by_}) (kube_node_status_allocatable{{resource="{r}",node=~"app-.*",{S}}})')
    per_node = f'max by (node) (label_replace({req("cpu", "node")}, "r", "c", "", "") or label_replace({req("memory", "node")}, "r", "m", "", ""))'
    n1_req = " or ".join(f'label_replace({n_minus_1(r, "요청")}, "k", "{r}", "", "")' for r in ("cpu", "memory"))
    requests = trend("노드 요청 ÷ 할당", "app 노드별 requests ÷ 할당 가능(CPU·메모리 중 큰 값)과 Site A N-1. 80% 주의·95% 위험(잠정, 표시 하한 20% = 주의선의 25%): 100%에 가까우면 옮겨 올 Pod가 Pending으로 쌓인다.",
                     (0, 0, 8, 6), [tgt(nsite(per_node), "{{s}}·{{node}}"), tgt(f'max({n1_req}) and on () count(up{{{S},site="jammy-a"}}) > 0', "N-1 (A)")], "percentunit", 0.8)
    lines(requests, 0.8, 0.95, softmax=False)
    requests["fieldConfig"]["defaults"].update({"min": 0})
    requests["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = 0.2

    load = by_host(*(f'node_load1{{{j}}} / on (instance) group_left () count by (instance) (node_cpu_seconds_total{{{j},mode="idle"}})'
                     for j in (node, vm)), "max")

    # History and per-host saturation move to Workload Detail.
    pend_wd = f'kube_pod_status_scheduled{{{WD_NS},condition="false",{S}}} == 1'
    pend = f'count by (p) (label_replace({pend_wd}, "p", "$1", "pod", "(?:jammy-platform-)?(.+?)-[a-z0-9]+-[a-z0-9]+"))'
    def named(e, label):
        return f'label_replace(label_replace({e}, "h", "A·$1", "{label}", "(.*)"), "h", "B·$1", "{label}", "(.*-b[12])")'
    ready = f'max by (site, node) (kube_node_status_condition{{condition="Ready",status="true",{S}}})'
    # Four timelines so that each stays within the 8-series cap of check_dashboards.sh.
    by_node = lambda pat: ready.replace('status="true",', f'status="true",node=~"{pat}",')
    states = [base("state-timeline", f"{title} 상태 이력", "초록 정상, 빨강 NotReady/응답 없음, 빈칸 지표 없음.", (n * 6, 0, 6, 7),
                   [tgt(named(e, "node"), "{{h}}")], "short", thresholds=th("red", (1, "#37703A")),
                   mappings=[{"type": "value", "options": {"1": {"text": "Ready", "color": "#37703A", "index": 0},
                                                           "0": {"text": "Down", "color": "red", "index": 1}}}])
              for n, (title, e) in enumerate((
                  ("app 노드", by_node("app-.*")), ("control plane", by_node("cp-.*")),
                  ("DB VM", f'max by (node) (up{{{vm},node=~"db-.*"}})'),
                  ("JetStream·S3 VM", f'max by (node) (up{{{vm},node=~"js-.*|s3-.*"}})')))]
    waiting = base("state-timeline", "Pending Pod 이력", "PodScheduled=false였던 구간.", (0, 5, 16, 4),
                   [tgt(f'{pend} or on () label_replace(vector(0), "p", "Pending 없음", "", "")', "{{p}}")], "short",
                   thresholds=th("#37703A", (1, "red")),
                   mappings=[{"type": "value", "options": {"0": {"text": "OK", "color": "#37703A", "index": 0}}},
                             {"type": "range", "options": {"from": 1, "to": 99, "result": {"text": "Pending", "color": "red", "index": 1}}}])
    for s in states:
        s["gridPos"]["h"] = 5
    for p in (*states, waiting):
        p["fieldConfig"]["defaults"]["color"] = {"mode": "fixed", "fixedColor": GREY}
        p["fieldConfig"]["defaults"]["custom"] = {"fillOpacity": 90, "lineWidth": 0}
        p["options"] = {"mergeValues": True, "showValue": "never", "rowHeight": 0.85,
                        "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                        "tooltip": {"mode": "single", "sort": "none"}}
    io = host(lambda j: f'rate(node_disk_io_time_seconds_total{{{j},device!~"loop.*|dm.*|sr.*"}}[{RI}])', "max")
    psi = host(lambda j: f'rate(node_pressure_memory_waiting_seconds_total{{{j}}}[{RI}])', "max")

    def sat(title, desc, e, unit, warn=None, crit=None, smax=None):
        p = ts(title, desc, (0, 0, 8, 6), [tgt(top(compact_host(e), 5), "{{h}}")], unit)
        p["fieldConfig"]["defaults"]["min"] = 0
        if warn is not None and crit is not None:
            lines(p, warn, crit, softmax=False)
            p["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "dashed"}
        if smax is not None:
            p["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = smax
        return p
    throt_h = f'label_replace(label_replace(increase(node_cpu_package_throttles_total{{{node}}}[{RI}]), "h", "A·$1", "site", "(.*)"), "h", "B·$1", "site", "(jammy-b[12])")'
    HISTORY[:] = [*states, waiting,
                  sat("코어당 load", "1분 load ÷ 코어 수, 상위 5. 0.7 주의·1.0 위험(잠정, 코어당 실행 대기 큐 기준, 표시 하한 0.175 = 주의선의 25%).", load, "short", 0.7, 1.0, 0.175),
                  sat("메모리 압박 (PSI)", "메모리를 기다린 시간 비율, 상위 5. 1% 주의·5% 위험(잠정, §24, 표시 하한 0.25% = 주의선의 25%).", psi, "percentunit", 0.01, 0.05, 0.0025),
                  sat("디스크 IO busy", "상위 5. 56% 주의·80% 위험(잠정, §24, 표시 하한 14% = 주의선의 25%).", io, "percentunit", 0.56, 0.8, 0.14),
                  requests, sat("써멀 throttle (구간 횟수)", "CPU 패키지 열 throttle 횟수. 노트북 호스트(a1·a2)는 평소에도 발생해(7일 15분 창의 69%·20%) 위험선이 없다. 온도 경보는 Infra 'CPU 온도'.",
                      f'sum by (h) ({throt_h})', "none"),
                  nic_errors]
    return panels


# =================================================================== Workload Detail
def workload_detail():
    global _ids
    _ids = iter(range(1, 200))
    S = 'site=~"$site"'
    pf = f'{WD_NS},container!="",container=~"$service",node=~"$node",pod=~"$pod",{S}'
    info = f'kube_pod_info{{{WD_NS},node=~"$node",pod=~"$pod",{S}}}'
    jn = f'* on (site, pod) group_left (node) {info}'
    panels = []
    y = 0

    def row(title):
        nonlocal y
        panels.append({"id": next(_ids), "type": "row", "title": title, "collapsed": False,
                       "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []})
        y += 1

    row("1. 노드 요약 ($node)")
    alloc = lambda r: f'sum by (node) (kube_node_status_allocatable{{resource="{r}",node=~"app-.*",node=~"$node",{S}}})'
    host = 'label_replace(label_replace({e}, "node", "app-$1", "site", "jammy-(main|a1|a2|b1|b2)"), "node", "app-main", "node", "app-main")'
    nic_rx_sat = (f'max by (site) (rate(node_network_receive_bytes_total{{job="node",device=~"eno1|enp2s0|enx.*|bond0",site=~"$site"}}[{RI}]) '
                  '/ on (site, device) group_left() ('
                  '(node_network_speed_bytes{job="node",device="bond0",site=~"$site"} * on (site) group_left() (max by (site) (node_bonding_active{job="node",master="bond0",site=~"$site"}) > 0)) '
                  'or (node_network_speed_bytes{job="node",device=~"eno1|enp2s0|enx.*",site=~"$site"} unless on (site) node_network_speed_bytes{job="node",device="bond0",site=~"$site"})))')
    p_cpu = ts("노드 CPU (사용/할당 가능)", "k8s 노드에서 모든 컨테이너 CPU 사용 ÷ 할당 가능 CPU. 70% 주의·85% 위험(잠정, 노드 CPU 포화 기준).", (0, y, 6, 6),
               [tgt(nsite(f'sum by (node) (rate(container_cpu_usage_seconds_total{{container!="",node=~"$node",{S}}}[{RI}])) / {alloc("cpu")}'), "{{s}}·{{node}}")],
               "percentunit", NODE_OV)
    lines(p_cpu, 0.7, 0.85, softmax=False)
    p_mem = ts("노드 메모리 (사용/할당 가능)", "k8s 노드의 컨테이너 working set ÷ 할당 가능 메모리. 75% 주의·90% 위험(잠정, kubelet eviction 여유 기준).", (6, y, 6, 6),
               [tgt(nsite(f'sum by (node) (container_memory_working_set_bytes{{container!="",node=~"$node",{S}}}) / {alloc("memory")}'), "{{s}}·{{node}}")],
               "percentunit", NODE_OV)
    lines(p_mem, 0.75, 0.9, softmax=False)
    p_dsk = ts("호스트 디스크 (노드가 올라간 호스트)", "app-X 노드가 올라간 호스트 jammy-X의 가장 많이 찬 파일시스템. 70% 주의·85% 위험(kubelet nodefs/imagefs 기준).", (12, y, 6, 6),
               [tgt(nsite(host.format(e='max by (site) (1 - node_filesystem_avail_bytes{job="node",fstype=~"ext4|xfs|btrfs",site=~"$site"} / node_filesystem_size_bytes{job="node",fstype=~"ext4|xfs|btrfs",site=~"$site"})') + ' and on (node) kube_node_info{node=~"$node"}'), "{{s}}·{{node}}")],
               "percentunit", NODE_OV)
    lines(p_dsk, 0.7, 0.85, softmax=False)
    p_nic = ts("호스트 NIC 수신 ÷ 링크 속도", "app-X 노드가 올라간 호스트 jammy-X의 수신 처리량 ÷ 링크 속도. 56% 주의·80% 위험(§24 잠정 운영선).", (18, y, 6, 6),
               [tgt(nsite(host.format(e=nic_rx_sat) + ' and on (node) kube_node_info{node=~"$node"}'), "{{s}}·{{node}}")],
               "percentunit", NODE_OV)
    lines(p_nic, 0.56, 0.8, softmax=False)
    for p, smax in ((p_cpu, 0.175), (p_mem, 0.1875), (p_dsk, 0.175), (p_nic, 0.14)):
        p["fieldConfig"]["defaults"]["min"] = 0
        p["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = smax
    panels += [p_cpu, p_mem, p_dsk, p_nic]
    y += 6

    row("2. 노드의 Pod")
    ready = f'min by (site, pod, container) (kube_pod_container_status_ready{{{WD_NS},container=~"$service",{S}}}) {jn}'
    cpu_u = f'rate(container_cpu_usage_seconds_total{{{pf}}}[1m])'
    mem_u = f'container_memory_working_set_bytes{{{pf}}}'
    # build ratio targets explicitly to keep selectors readable
    def res_sel(kind, r):
        return f'kube_pod_container_resource_{kind}{{{WD_NS},resource="{r}",container=~"$service",{S}}}'
    targets = [tgt(ready),
               tgt(f'sum by (site, pod, container) ({cpu_u}) / sum by (site, pod, container) ({res_sel("limits", "cpu")})'),
               tgt(f'sum by (site, pod, container) ({mem_u}) / sum by (site, pod, container) ({res_sel("limits", "memory")})'),
               tgt(f'sum by (site, pod, container) ({cpu_u}) / sum by (site, pod, container) ({res_sel("requests", "cpu")})'),
               tgt(f'sum by (site, pod, container) ({mem_u}) / sum by (site, pod, container) ({res_sel("requests", "memory")})'),
               tgt(f'sum by (site, pod, container) (rate(container_cpu_cfs_throttled_periods_total{{{pf}}}[1m])) / sum by (site, pod, container) (rate(container_cpu_cfs_periods_total{{{pf}}}[1m]))')]
    for t in targets:
        # Row key = pod / container; strip common "jammy-platform-" prefix and ReplicaSet hash.
        joined = f'label_replace(label_join({t["expr"]}, "pc", " / ", "pod", "container"), "pc", "$1", "pc", "jammy-platform-(.*)")'
        t["expr"] = f'label_replace({joined}, "pc", "${{1}}${{2}}", "pc", "(.*)-[a-z0-9]{{6,10}}(-[a-z0-9]{{5}} / .*)")'
    pod_status_map = [{"type": "value", "options": {
        "1": {"text": "OK", "color": "transparent", "index": 0},
        "0": {"text": "DOWN", "color": CRIT, "index": 1}}},
        {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "transparent", "index": 2}}}]
    pods = table("Pod 목록 (노드·서비스별)", "전체 jammy Pod. ready(OK/DOWN), CPU·MEM의 limit 대비와 request 대비, CPU throttle. limit 대비 70% 노랑·90% 빨강, throttle 10% 노랑·25% 빨강(잠정, §16). 정상 셀은 색을 채우지 않는다.",
                 (0, y, 24, 10), targets, "pc",
                 {"A": "ready", "B": "CPU/limit", "C": "MEM/limit", "D": "CPU/req", "E": "MEM/req", "F": "throttle"},
                 unit="percentunit", thresholds=th("transparent", (0.7, WARN), (0.9, CRIT)), decimals=0,
                 overrides=[ov("Value #A", [{"id": "mappings", "value": pod_status_map}], "byName"),
                            ov("Value #D", [cell("auto")], "byName"), ov("Value #E", [cell("auto")], "byName"),
                            ov("Value #F", [{"id": "thresholds", "value": th("transparent", (0.1, WARN), (0.25, CRIT))}], "byName"),
                            ov("/^container( 1)?$/", [cell("auto"), {"id": "displayName", "value": "서비스"}]),
                            ov("/^node( 1)?$/", [cell("auto"), {"id": "displayName", "value": "노드"}, {"id": "mappings", "value": NODE_NAMES}]),
                            ov("pc", [{"id": "displayName", "value": "Pod"}, {"id": "mappings", "value": [
                                {"type": "regex", "options": {"pattern": "^(.*) / .*$", "result": {"text": "$1", "index": 0}}}]}], "byName"),
                            ov("/^(site|container|node|pod) [1-9]$/", [{"id": "custom.hidden", "value": True}]),
                            ov("/^(container|node)( 1)?$/", [{"id": "custom.hidden", "value": False}])],
                 sort=("CPU/limit", True), key_width=280, hidden=("site 1",))
    panels.append(pods)
    y += 10

    def pod_workload(e):
        w = f'label_replace({e}, "workload", "$1", "pod", "(?:jammy-platform-)?(.*)")'
        w = f'label_replace({w}, "workload", "instr-api$1", "workload", "instruction-api(.*)")'
        w = f'label_replace({w}, "workload", "op-dash$1", "workload", "operator-dashboard(.*)")'
        w = f'label_replace({w}, "workload", "dag-proc$1", "workload", "airflow-b1-dag-processor(.*)")'
        w = f'label_replace({w}, "workload", "$1", "workload", "(.*)-[a-z0-9]{{6,10}}-[a-z0-9]{{5}}")'
        w = f'label_replace({w}, "ns", "af:", "namespace", "airflow-test")'
        w = f'label_replace({w}, "ns", "", "ns", "^$")'
        return f'label_join({w}, "workload", "", "ns", "workload")'

    row("3. Pod별 CPU·메모리·throttling (서비스별 반복, 상위 8 Pod)")
    rp = f'{WD_NS},container="$service",node=~"$node",pod=~"$pod",{S}'
    cpu_lim = f'sum by (site, pod, namespace) (kube_pod_container_resource_limits{{{WD_NS},resource="cpu",container="$service",pod=~"$pod",{S}}})'
    mem_lim = f'sum by (site, pod, namespace) (kube_pod_container_resource_limits{{{WD_NS},resource="memory",container="$service",pod=~"$pod",{S}}})'
    pod_jn = f'* on (site, pod) group_left (node) max by (site, pod, node) ({info})'
    cpu_use = f'sum by (site, pod, namespace) (rate(container_cpu_usage_seconds_total{{{rp}}}[{RI}]))'
    mem_use = f'sum by (site, pod, namespace) (container_memory_working_set_bytes{{{rp}}})'
    thr_use = f'(sum by (site, pod, namespace) (rate(container_cpu_cfs_throttled_periods_total{{{rp}}}[{RI}])) / sum by (site, pod, namespace) (rate(container_cpu_cfs_periods_total{{{rp}}}[{RI}])))'
    p_r3_cpu = ts("$service · CPU ÷ limit", "Pod별 CPU 사용 ÷ limit, 상위 8개. 70% 주의·90% 위험(잠정).", (0, y, 8, 7),
                  [tgt(f'max by (s, node, workload) ({pod_workload(nsite(f"({cpu_use} / {cpu_lim}) {pod_jn}"))} and on (pod) topk(8, sum by (pod) (rate(container_cpu_usage_seconds_total{{{rp}}}[{RI}] @ end()))))', "{{s}}·{{node}}·{{workload}}")], "percentunit", NODE_OV)
    lines(p_r3_cpu, 0.7, 0.9)
    p_r3_mem = ts("$service · 메모리 ÷ limit", "Pod별 working set ÷ memory limit, 상위 8개. 80% 주의·90% 위험(커널·k8s OOM 한도, 표시 하한 20% = 주의선의 25%).", (8, y, 8, 7),
                  [tgt(f'max by (s, node, workload) ({pod_workload(nsite(f"({mem_use} / {mem_lim}) {pod_jn}"))} and on (pod) topk(8, sum by (pod) (container_memory_working_set_bytes{{{rp}}} @ end())))', "{{s}}·{{node}}·{{workload}}")], "percentunit", NODE_OV)
    lines(p_r3_mem, 0.8, 0.9)
    p_r3_thr = ts("$service · CPU throttling", "Pod별 CFS throttle 비율, 상위 8개. 점선: 10% 주의·25% 위험(잠정, 설계 §16, 표시 하한 2.5% = 주의선의 25%). 넘으면 요청이 CPU를 기다리며 쌓인다.", (16, y, 8, 7),
                  [tgt(f'max by (s, node, workload) ({pod_workload(nsite(f"{thr_use} {pod_jn}"))} and on (pod) topk(8, sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{{{rp}}}[{RI}] @ end()))))', "{{s}}·{{node}}·{{workload}}")],
                  "percentunit", NODE_OV)
    lines(p_r3_thr, 0.1, 0.25)
    rep = [p_r3_cpu, p_r3_mem, p_r3_thr]
    for p in rep:
        p["fieldConfig"]["defaults"]["min"] = 0
        p["repeat"], p["repeatDirection"], p["maxPerRow"] = "service", "v", 1
    panels += rep
    y += 7

    row("4. 앱 지표")
    http = "http_server_request_duration_seconds"
    asel = f'job="jammy",service=~"$service",node=~"$node",pod=~"$pod",{S}'
    # Same 8 node·service pairs for the whole range (chosen at its end), within the 8-series cap.
    top8 = f'and on (node, service) topk(8, sum by (node, service) (rate({http}_count{{{asel}}}[{RI}] @ end())))'
    panels += [
        ts("HTTP 요청 (/min, 노드·서비스별)", "노드·서비스별 분당 HTTP 요청. HTTP 지표가 있는 서비스(ingest, instruction-api, portal-web)만. 조회 구간 끝 시점 요청이 많은 상위 8개(노드·서비스).", (0, y, 8, 7),
           [tgt(nsite(f'sum by (node, service) (rate({http}_count{{{asel}}}[{RI}])) * 60 {top8}'), "{{s}}·{{node}}·{{service}}")], "suffix:/min", NODE_OV),
        ts("HTTP p95 (성공, 노드·서비스별)", "노드·서비스별 성공 요청 p95. 점선: 0.35초 주의, 0.5초 위험(alert IngestHighLatency 값). 지속되면 요청이 쌓이고 호출자 재시도가 는다.", (8, y, 8, 7),
           [tgt(nsite(f'histogram_quantile(0.95, sum by (node, service, le) (rate({http}_bucket{{{asel},http_route!="unmatched",http_response_status_code!~"5.."}}[{RI}]))) {top8}'), "{{s}}·{{node}}·{{service}}")], "s", NODE_OV),
        ts("Processor 처리 지연 (5분 최대)", "노드별 processor 커밋 배치의 수신 후 반영까지 걸린 시간(jammy_processor_lag_seconds), 5분 구간 최대값. 점선: 42초 주의, 60초 위험(1분 요약 창, alert ProcessorLagHigh). 계속 넘으면 raw 스트림에 쌓이고 portal 집계가 밀린다.", (16, y, 8, 7),
           [tgt(nsite(f'max by (node) (max_over_time(jammy_processor_lag_seconds{{{S},node=~"$node",pod=~"$pod"}}[5m]))'), "{{s}}·{{node}}·processor")], "s", NODE_OV),
    ]
    y += 7
    panels += [
        ts("이벤트당 바이트", "이벤트 1건당 수신(압축 전송) 바이트와 S3 저장 바이트, 노드별. 낮을수록 효율적(오버뷰에서 이동, R7).", (0, y, 6, 7),
           [tgt(nsite(f'sum by (node) (rate(jammy_ingest_bytes_total{{kind="wire",{S},node=~"$node"}}[{RI}])) / (sum by (node) (rate(jammy_ingest_events_total{{result="accepted",{S},node=~"$node"}}[{RI}])) > 0)'), "{{s}}·{{node}}·수신"),
            tgt(f'sum(rate(jammy_archiver_upload_bytes_total{{{S}}}[{RI}])) / (sum(rate(jammy_ingest_events_total{{result="accepted",{S}}}[{RI}])) > 0)', "전체·저장")],
           "bytes", NODE_OV),
        ts("Processor 대기 (건)", "노드별 processor consumer 대기 메시지(건). 0 근처 정상. 위험선은 오버뷰의 '적체 해소 시간'(초)에 있다.", (6, y, 4, 7),
           [tgt(nsite(f'sum by (node) (jammy_processor_consumer_pending{{{S},node=~"$node"}})'), "{{s}}·{{node}}·processor")],
           "none", NODE_OV, decimals=0, softmax=10),
        ts("Archiver 미확인 (건)", "노드별 archiver ack 대기 메시지(건). 0~2건 정상. 위험선은 오버뷰의 '적체 해소 시간'(초)에 있다.", (10, y, 4, 7),
           [tgt(nsite(f'sum by (node) (jammy_archiver_unacked_messages{{{S},node=~"$node"}})'), "{{s}}·{{node}}·archiver")],
           "none", NODE_OV, decimals=0, softmax=10),
    ]
    panels[-2]["fieldConfig"]["defaults"]["custom"]["fillOpacity"] = 0
    panels[-1]["fieldConfig"]["defaults"]["custom"]["fillOpacity"] = 0
    for moved, pos in zip(moved_nats(), ((14, y, 5, 7), (19, y, 5, 7))):
        moved["id"], moved["gridPos"] = next(_ids), dict(zip("xywh", pos))
        panels.append(moved)
    y += 7
    row("5. 노드 상태 이력·호스트 포화")
    for n, p in enumerate(copy.deepcopy(HISTORY)):
        p["id"] = next(_ids)
        g = p["gridPos"]
        if n == 4:  # Pending Pod 이력
            g["x"], g["y"], g["w"], g["h"] = 0, y + 5, 10, 4
        elif n == 9:  # 써멀 throttle sits next to Pending Pod 이력
            g["x"], g["y"], g["w"], g["h"] = 10, y + 5, 7, 4
        elif n == 10:  # NIC 오류·드롭 (/s) moved from Infra Health
            g["x"], g["y"], g["w"], g["h"] = 17, y + 5, 7, 4
        elif n >= 5:  # 4 saturation trends under Pending Pod 이력
            g["x"], g["y"], g["w"], g["h"] = (n - 5) * 6, y + 9, 6, 6
        else:
            g["y"] += y
        panels.append(p)
    y = max(p["gridPos"]["y"] + p["gridPos"]["h"] for p in panels)
    row("6. 서비스 자원 효율 ($service)")
    cpu_eff = f'sum by (container) (rate(container_cpu_usage_seconds_total{{{WD_NS},container=~"$service",container!="",{S}}}[1m])) / sum by (container) (kube_pod_container_resource_requests{{{WD_NS},resource="cpu",container=~"$service",{S}}})'
    mem_eff = f'sum by (container) (container_memory_working_set_bytes{{{WD_NS},container=~"$service",container!="",{S}}}) / sum by (container) (kube_pod_container_resource_requests{{{WD_NS},resource="memory",container=~"$service",{S}}})'
    site_alloc = f'sum by (site) (kube_pod_container_resource_requests{{{WD_NS},resource="cpu",node=~"app-.*",{S}}}) / sum by (site) (kube_node_status_allocatable{{resource="cpu",node=~"app-.*",{S}}})'
    panels += [
        bars("서비스별 CPU 사용 ÷ 요청", "서비스별 컨테이너 CPU 사용 ÷ requests. 80% 주의·100% 위험(잠정).", (0, y, 9, 6),
             [tgt(cpu_eff, "{{container}}")], "percentunit", th("green", (0.8, "yellow"), (1.0, "red")), 1, vmax=1.2),
        bars("서비스별 메모리 사용 ÷ 요청", "서비스별 컨테이너 working set ÷ requests. 80% 주의·100% 위험(잠정).", (9, y, 9, 6),
             [tgt(mem_eff, "{{container}}")], "percentunit", th("green", (0.8, "yellow"), (1.0, "red")), 1, vmax=1.2),
        stat("사이트별 할당 CPU (requests ÷ allocatable)", "사이트별 app 노드 CPU requests ÷ 할당 가능 CPU. 70% 주의·85% 위험(잠정).", (18, y, 6, 3),
             [tgt(site(site_alloc), "{{s}}", instant=True)], "percentunit", th("green", (0.7, "yellow"), (0.85, "red")), 1,
             color_mode="value", text_mode="value_and_name", value_size=22, title_size=12, orientation="vertical"),
    ]
    y += 6
    row("7. 인프라 상세")
    infra_layout = [
        (0, y, 8, 7), (8, y, 8, 7), (16, y, 8, 7),
        (0, y + 7, 12, 6), (12, y + 7, 12, 6),
        (0, y + 13, 12, 6), (12, y + 13, 12, 6),
        (0, y + 19, 12, 6), (12, y + 19, 12, 6),
        (0, y + 25, 24, 6),
    ]
    for p, (px, py, pw, ph) in zip(copy.deepcopy(MOVED_INFRA), infra_layout):
        p["id"] = next(_ids)
        p["gridPos"] = dict(x=px, y=py, w=pw, h=ph)
        panels.append(p)
    for panel in panels + rep:
        if panel["type"] != "timeseries":
            continue
        t = panel.get("title", "")
        if t.startswith("HTTP p95"):
            lines(panel, P95_WARN, P95_CRIT)
        elif t.startswith("Processor 처리 지연"):
            lines(panel, LAG_WARN, LAG_CRIT)
        elif t.endswith("CPU throttling"):
            lines(panel, 0.1, 0.25, softmax=False)

    # ---- K8s 전체 현황: cluster view on top, the existing panels below under 'Pod · 서비스 상세'
    by_title = {p["title"]: p for p in panels}
    take = ("노드 요청 ÷ 할당", "Pod 메모리 ÷ limit", "Pod CPU throttling")
    charts = [by_title[t] for t in take]
    panels = [p for p in panels if p not in charts]
    # the saturation row lost one panel: the other three share its width
    sat = [p for p in panels if p["title"] in ("코어당 load", "메모리 압박 (PSI)") or (p["title"] == "디스크 IO busy" and p["gridPos"]["w"] == 6)]
    for i, p in enumerate(sat):
        p["gridPos"].update(x=8 * i, w=8)
    y7 = next(p["gridPos"]["y"] for p in panels if p["type"] == "row" and p["title"].startswith("7."))
    tail = [p for p in panels if p["gridPos"]["y"] > y7]
    for p, (px, py, pw, ph) in zip(tail, [(0, 0, 8, 7), (8, 0, 8, 7), (16, 0, 8, 7), (0, 7, 12, 6), (12, 7, 12, 6),
                                          (0, 13, 12, 6), (12, 13, 12, 6), (0, 19, 24, 6)]):
        p["gridPos"] = dict(x=px, y=y7 + 1 + py, w=pw, h=ph)
    assert len(tail) == 8, len(tail)
    for p in panels:
        p["gridPos"]["y"] += 12
    A = f'site=~"$site"'
    nodes_m = f'count(max by (node) (kube_node_status_condition{{condition="Ready",status="true",{A}}} == 1)) or vector(0)'
    nodes_n = f'count(max by (node) (kube_node_info{{{A}}}))'
    top = [{"id": next(_ids), "type": "row", "title": "K8s 전체 현황", "collapsed": False,
            "gridPos": {"x": 0, "y": 0, "w": 24, "h": 1}, "panels": []}]
    top.append(text_tile("노드 Ready", "Ready인 k3s 노드 수 / 전체 노드 수. 하나라도 빠지면 빨강(alert NodeNotReady, critical). 사이트 필터를 따른다.",
                         (0, 1, 4, 3), f'(({nodes_m}) < bool ({nodes_n})) * 2', [("m", nodes_m), ("n", nodes_n)], "${1}/${2}", None, size=26))
    cnt = lambda title, desc, x, e, steps, unit="none", dec=0, nv="No data": stat(
        title, desc, (x, 1, 4, 3), [tgt(e, "", instant=True)], unit, th("transparent", *steps), dec, color_mode="background",
        value_size=26, title_size=13, no_value=nv)
    top += [
        cnt("미준비 워크로드", "replica가 모자란 Deployment(unavailable) + StatefulSet(ready < 설정) + DaemonSet(unavailable) 수(모든 namespace). 0이면 정상, 1개 이상이면 노랑. 세 종류의 지표가 모두 없으면 합계를 0으로 보이지 않고 No data로 둔다.", 4,
            f'(((count(kube_deployment_status_replicas_unavailable{{{A}}} > 0) or vector(0)) '
            f'+ (count((kube_statefulset_replicas{{{A}}} - kube_statefulset_status_replicas_ready{{{A}}}) > 0) or vector(0)) '
            f'+ (count(kube_daemonset_status_number_unavailable{{{A}}} > 0) or vector(0))) '
            f'and on () (count(kube_deployment_status_replicas_unavailable{{{A}}}) or count(kube_statefulset_status_replicas_ready{{{A}}}) '
            f'or count(kube_daemonset_status_number_unavailable{{{A}}})))', [(1, WARN)]),
        cnt("Pending·Failed Pod", "Pending 또는 Failed 단계인 Pod 수(alert PodNotStarted와 같은 기준). 0이면 정상, 1개 이상이면 노랑.", 8,
            f'sum(kube_pod_status_phase{{phase=~"Pending|Failed",{A}}})', [(1, WARN)]),
        cnt("재시작 (최근 1시간)", "최근 1시간 동안 컨테이너 재시작 횟수 합(지표가 없으면 0이 아니라 No data). 3회 이상 노랑(alert PodRestartsHigh가 15분에 3회 이상으로 울리는 것에 맞춘 잠정선).", 12,
            f'sum(increase(kube_pod_container_status_restarts_total{{{A}}}[1h]))', [(3, WARN)], dec=0),
        cnt("OOM 종료 (최근 1시간)", "최근 1시간 동안 메모리 limit 초과로 컨테이너가 강제 종료된 횟수(container_oom_events_total). 0이면 정상, 1회 이상이면 노랑.", 16,
            f'sum(increase(container_oom_events_total{{{A}}}[1h]))', [(1, WARN)], dec=0),
        cnt("API server 5xx", "kube-apiserver 요청 중 5xx 응답 비율(최근 5분). 1% 노랑, 5% 빨강(ingest 5xx와 같은 잠정선).", 20,
            f'(sum(rate(apiserver_request_total{{code=~"5..",{A}}}[5m])) or sum(rate(apiserver_request_total{{{A}}}[5m])) * 0) / sum(rate(apiserver_request_total{{{A}}}[5m]))',
            [(0.01, WARN), (0.05, CRIT)], unit="percentunit", dec=1),
    ]
    node_req, mem_top, thr_top = charts

    def req_chart(res, title, x):
        e = (f'sum by (node) (kube_pod_container_resource_requests{{resource="{res}",node=~"app-.*",node=~"$node",{A}}}) '
             f'/ sum by (node) (kube_node_status_allocatable{{resource="{res}",node=~"app-.*",node=~"$node",{A}}}) * 100')
        c = ts(title, f"app 노드별 {res} requests ÷ 할당 가능(%). 80% 주의·95% 위험(잠정): 100%에 가까우면 옮겨 올 Pod가 Pending으로 쌓인다.",
               (x, 4, 6, 7), [tgt(nsite(e), "{{s}}·{{node}}")], "percent", NODE_OV)
        lines(c, 80, 95, softmax=False)
        c["fieldConfig"]["defaults"]["min"] = 0
        c["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = 50
        return c
    node_req = req_chart("cpu", "노드 CPU 요청 ÷ 할당 가능", 0)
    rst = req_chart("memory", "노드 메모리 요청 ÷ 할당 가능", 6)
    mem_top["title"], thr_top["title"] = "메모리 ÷ limit (상위)", "CPU throttling (상위)"
    for c, x in zip((mem_top, thr_top), (12, 18)):
        c["id"] = next(_ids)
        c["gridPos"] = {"x": x, "y": 4, "w": 6, "h": 7}
    top += [node_req, rst, mem_top, thr_top]
    top.append({"id": next(_ids), "type": "row", "title": "Pod · 서비스 상세", "collapsed": False,
                "gridPos": {"x": 0, "y": 11, "w": 24, "h": 1}, "panels": []})
    panels = top + panels
    return panels


# =================================================================== DR·HA
def bys(e):
    return f'max by (s) ({site(e)})'


def b_headroom(r):
    need = f'max_over_time(sum(kube_pod_container_resource_requests{{{JS},site="jammy-a",resource="{r}"}})[1d:10m])'
    have = f'sum(kube_node_status_allocatable{{site="jammy-b",node=~"app-b.*",resource="{r}"}})'
    return f'(1 - {need} / {have})'


# Share of Site B worker capacity left after placing all Site A jammy requests (min of CPU and memory).
B_HEADROOM = f'min(label_replace({b_headroom("cpu")}, "r", "cpu", "", "") or label_replace({b_headroom("memory")}, "r", "mem", "", ""))'


def dr_ha():
    global _ids
    _ids = iter(range(1, 200))
    ready_b = lambda d: f'min(kube_deployment_status_replicas_ready{{{JS},site="jammy-b",deployment="jammy-platform-{d}"}} > bool 0)'
    standby_ready = (f'count((label_replace({ready_b("instruction-api")}, "c", "1", "", "") or label_replace({ready_b("operator-dashboard")}, "c", "2", "", "") '
                     f'or label_replace(min(pg_up{{job="postgres",site="jammy-b"}}), "c", "3", "", "") '
                     f'or label_replace(min(up{{job="nats",site="jammy-b",target="js-b1"}}), "c", "4", "", "") '
                     f'or label_replace(count(jetstream_stream_source_lag{{site="jammy-b"}}) >= bool 4, "c", "5", "", "") '
                     f'or label_replace({B_HEADROOM} >= bool 0, "c", "6", "", "")) == 1) == bool 6 or vector(0)')

    # Redundancy spare table (top-left): reuses Fleet Overview chip queries/thresholds.
    lbl_item = lambda i, e: f'label_replace({e}, "item", "{i}", "", "")'
    rt = 'max by (router) (jammy_router_probe_success)'
    rt_m, rt_n = f'count({rt} == 1) or vector(0)', f'count({rt})'
    rt_r1 = 'max(jammy_router_probe_success{router="jammy-r1"})'
    rt_r2 = 'max(jammy_router_probe_success{router="jammy-r2"})'
    gw2_on = '((count(jammy_gw_router2_active == 1) or vector(0)) > bool 0)'
    has_rt = f'and on () (({rt_n}) > 0)'

    ing_a = 'http_server_request_duration_seconds_count{service="ingest",http_route="/v1/batches",http_request_method="POST",http_response_status_code="202",site="jammy-a"}'
    bn = f'sum by (node) (rate({ing_a}[3m])) * 60'
    bl_hi = f'max({bn})'
    bl_lo = f'(min({bn}) and on () (count({bn}) == 2)) or (0 * max({bn}))'
    bl_n = lambda n: f'sum(rate({ing_a[:-1]},node="{n}"}}[3m])) * 60 or (0 * {bl_hi})'
    a1_up, a2_up = f'(({bl_n("app-a1")}) >= bool 0.5)', f'(({bl_n("app-a2")}) >= bool 0.5)'

    nats_ok = 'count(gnatsd_healthz_status{job="nats",site="jammy-a"} == 0) or vector(0)'
    nats_tot = 'count(last_over_time(gnatsd_healthz_status{job="nats",site="jammy-a"}[1d]))'
    has_nats = f'and on () (({nats_tot}) > 0)'

    prim = 'count(pg_up{job="postgres"} == 1 and on (db_node) (pg_replication_is_replica{job="postgres"} == 0)) or vector(0)'
    sync = 'count(max by (application_name) (pg_stat_replication_pg_wal_lsn_diff{job="postgres",state="streaming",application_name=~"db_a[12]"})) or vector(0)'
    has_pg = 'and on () (count(up{job="postgres",site="jammy-a"}) > 0)'

    pm = 'count(probe_success{job="blackbox_path"} == 1) or vector(0)'
    pn = 'count(probe_success{job="blackbox_path"})'
    pf = ('(count(jammy_wg2_tailscale_active{job="node"} == 1) or vector(0)) '
          '+ (count(jammy_gw_router2_active{job="node"} == 1) or vector(0))')
    has_path = f'and on () (({pn}) > 0)'

    holders = 'sum(jammy_dispatcher_lease_active)'
    b_holds = 'sum(jammy_dispatcher_lease_active{site="jammy-b"}) or vector(0)'
    has_lease = 'and on () (count(jammy_dispatcher_lease_active) > 0)'

    red_rows = [
        ("1",
         f'(clamp_max(clamp_max((({rt_m}) < bool ({rt_n})) + ({gw2_on}), 1) + (({rt_m}) < bool 1) * 2, 2)) {has_rt}',
         f'(100 + ({rt_m})) {has_rt}',
         f'(100 + ({rt_r1}) * 4 + ({rt_r2}) * 2 + ({gw2_on})) {has_rt}'),
        ("2",
         f'((clamp_max((({bl_lo}) / ({bl_hi}) < bool 0.5) + (({bl_lo}) < bool 0.5) * 2, 2)) and on () (({bl_hi}) >= 1)) or (vector(-2) and on () (({bl_hi}) < 1))',
         f'((200 + ({a1_up}) + ({a2_up})) and on () (({bl_hi}) >= 1)) or (vector(-2) and on () (({bl_hi}) < 1))',
         f'((200 + ({a1_up}) * 4 + ({a2_up}) * 2 + (({bl_lo}) / ({bl_hi}) < bool 0.5)) and on () (({bl_hi}) >= 1)) or (vector(208) and on () (({bl_hi}) < 1))'),
        ("3",
         f'((({nats_ok}) < bool 3) + (({nats_ok}) < bool 2)) {has_nats}',
         f'(300 + clamp_max({nats_ok}, 3)) {has_nats}',
         f'(300 + clamp_max({nats_ok}, 3)) {has_nats}'),
        ("4",
         f'clamp_max((({prim}) < bool 1) * 2 + (({sync}) < bool 2) + (({sync}) < bool 1), 2) {has_pg}',
         f'(400 + ({prim}) * 10 + clamp_max({sync}, 2)) {has_pg}',
         f'(400 + ({prim}) * 10 + clamp_max({sync}, 2)) {has_pg}'),
        ("5",
         f'clamp_max(clamp_max((({pm}) < bool ({pn})) + (({pf}) > bool 0), 1) + (({pm}) < bool 1) * 2, 2) {has_path}',
         f'(500 + clamp_max({pm}, 5)) {has_path}',
         f'(500 + clamp_max({pm}, 5) * 2 + (({pf}) > bool 0)) {has_path}'),
        ("6",
         f'((({holders}) != bool 1) * 2) {has_lease}',
         f'(600 + clamp_max({holders}, 2)) {has_lease}',
         f'(600 + (({holders}) == bool 1) * (1 + (({b_holds}) > bool 0)) + (({holders}) > bool 1) * 3) {has_lease}'),
    ]
    st_expr = " or ".join(f'({lbl_item(i, s)} or {lbl_item(i, "vector(-1)")})' for i, s, _, _ in red_rows)
    sp_expr = " or ".join(lbl_item(i, sp) for i, _, sp, _ in red_rows)
    ds_expr = " or ".join(lbl_item(i, ds) for i, _, _, ds in red_rows)

    item_map = [{"type": "value", "options": {
        "1": {"text": "공유기", "index": 0}, "2": {"text": "앱 노드 수신", "index": 1},
        "3": {"text": "NATS 클러스터", "index": 2}, "4": {"text": "DB 동기 standby", "index": 3},
        "5": {"text": "경로", "index": 4}, "6": {"text": "lease 보유 사이트", "index": 5},
    }}]
    red_state_map = [{"type": "value", "options": {
        "0": {"text": "정상", "color": OK_BG, "index": 0},
        "1": {"text": "예비 감소", "color": WARN, "index": 1},
        "2": {"text": "예비 없음", "color": CRIT, "index": 2},
        "-1": {"text": "데이터 없음", "color": GREY, "index": 3},
        "-2": {"text": "유휴", "color": GREY, "index": 4},
    }}]
    spare_map = [{"type": "value", "options": {
        "102": {"text": "2/2", "index": 0}, "101": {"text": "1/2", "index": 1}, "100": {"text": "0/2", "index": 2},
        "202": {"text": "2/2", "index": 3}, "201": {"text": "1/2", "index": 4}, "200": {"text": "0/2", "index": 5},
        "-2": {"text": "유휴", "index": 6},
        "303": {"text": "3/3", "index": 7}, "302": {"text": "2/3", "index": 8}, "301": {"text": "1/3", "index": 9}, "300": {"text": "0/3", "index": 10},
        "412": {"text": "2/2", "index": 11}, "411": {"text": "1/2", "index": 12}, "410": {"text": "0/2", "index": 13},
        "402": {"text": "0/2", "index": 14}, "401": {"text": "0/2", "index": 15}, "400": {"text": "0/2", "index": 16},
        "505": {"text": "5/5", "index": 17}, "504": {"text": "4/5", "index": 18}, "503": {"text": "3/5", "index": 19},
        "502": {"text": "2/5", "index": 20}, "501": {"text": "1/5", "index": 21}, "500": {"text": "0/5", "index": 22},
        "601": {"text": "1개 사이트", "index": 23}, "600": {"text": "0개", "index": 24}, "602": {"text": "2개+", "index": 25},
    }}]
    desc_map = [{"type": "value", "options": {
        "106": {"text": "공유기 2/2 · r1·r2 정상 · router1 사용 중", "index": 0},
        "107": {"text": "공유기 2/2 · r1·r2 응답 · gateway가 router2 사용 중", "index": 1},
        "102": {"text": "공유기 1/2 · r1 꺼짐 · router1 사용 중", "index": 2},
        "103": {"text": "공유기 1/2 · r1 꺼짐 · gateway가 router2 사용 중", "index": 3},
        "104": {"text": "공유기 1/2 · r2 꺼짐 · router1 사용 중", "index": 4},
        "105": {"text": "공유기 1/2 · r2 꺼짐 · gateway가 router2 사용 중", "index": 5},
        "100": {"text": "공유기 0/2 · r1·r2 모두 꺼짐", "index": 6},
        "101": {"text": "공유기 0/2 · r1·r2 모두 꺼짐 · router2 전환", "index": 7},
        "206": {"text": "앱 수신 2/2 · app-a1·app-a2 균형 수신", "index": 8},
        "207": {"text": "앱 수신 2/2 · 수신 편중 (한쪽 50% 미만)", "index": 9},
        "202": {"text": "앱 수신 1/2 · app-a1 수신 멈춤", "index": 10}, "203": {"text": "앱 수신 1/2 · app-a1 수신 멈춤", "index": 11},
        "204": {"text": "앱 수신 1/2 · app-a2 수신 멈춤", "index": 12}, "205": {"text": "앱 수신 1/2 · app-a2 수신 멈춤", "index": 13},
        "200": {"text": "앱 수신 0/2 · 수신 없음", "index": 14}, "201": {"text": "앱 수신 0/2 · 수신 없음", "index": 15},
        "208": {"text": "유휴 (수신 부하 < 1/분)", "index": 16},
        "303": {"text": "NATS 3/3 · js-main·a1·a2 정상 (quorum 여유)", "index": 17},
        "302": {"text": "NATS 2/3 · 1대 중단 (quorum 유지, 예비 없음)", "index": 18},
        "301": {"text": "NATS 1/3 · quorum 상실", "index": 19},
        "300": {"text": "NATS 0/3 · 전체 중단", "index": 20},
        "412": {"text": "DB 2/2 · primary 정상 · 동기 standby db-a1·a2", "index": 21},
        "411": {"text": "DB 1/2 · primary 정상 · 동기 standby 1대 끊김", "index": 22},
        "410": {"text": "DB 0/2 · primary 정상 · 동기 standby 없음", "index": 23},
        "400": {"text": "DB 0/2 · primary 없음 (쓰기 불가)", "index": 24},
        "401": {"text": "DB 0/2 · primary 없음 (쓰기 불가)", "index": 25},
        "402": {"text": "DB 0/2 · primary 없음 (쓰기 불가)", "index": 26},
        "510": {"text": "경로 5/5 · A·B 전체 정상", "index": 27},
        "511": {"text": "경로 5/5 · 우회 경로(tailscale/router2) 사용 중", "index": 28},
        "508": {"text": "경로 일부 실패 (남은 경로 있음)", "index": 29}, "509": {"text": "경로 일부 실패 · 우회 경로 사용 중", "index": 30},
        "506": {"text": "경로 일부 실패 (남은 경로 있음)", "index": 31}, "507": {"text": "경로 일부 실패 · 우회 경로 사용 중", "index": 32},
        "504": {"text": "경로 일부 실패 (남은 경로 있음)", "index": 33}, "505": {"text": "경로 일부 실패 · 우회 경로 사용 중", "index": 34},
        "502": {"text": "경로 일부 실패 (남은 경로 있음)", "index": 35}, "503": {"text": "경로 일부 실패 · 우회 경로 사용 중", "index": 36},
        "500": {"text": "경로 0/5 · 전체 도달 불가", "index": 37}, "501": {"text": "경로 0/5 · 전체 도달 불가", "index": 38},
        "601": {"text": "Site A 단독 보유 (정상)", "index": 39},
        "602": {"text": "Site B 단독 보유 (failover)", "index": 40},
        "600": {"text": "lease 보유자 없음 (쓰기 중단)", "index": 41},
        "603": {"text": "중복 보유 (split-brain 위험)", "index": 42},
    }}]
    red_tbl = table(
        "이중화 예비",
        "장비 한 대·공유기 한 대가 빠져도 예비가 남았는지 한눈에 본다. 초록 = 예비 충분, 노랑 = 예비 감소(한 대 빠짐 또는 우회/전환 중), 빨강 = 예비 없음(단일 장애점/중단), 회색 = 데이터 없음(또는 유휴). Fleet Overview 칩(공유기·수신 균형·NATS·DB)과 같은 식·기준을 쓴다. probe는 vantage(jammy-a1, 나중에 a2) 중 하나라도 응답하면 확인된 것으로 본다.",
        (0, 0, 12, 8),
        [tgt(st_expr), tgt(sp_expr), tgt(ds_expr)],
        "item", {"A": "상태", "B": "남은 예비", "C": "설명"},
        overrides=[
            ov("item", [{"id": "displayName", "value": "항목"}, {"id": "mappings", "value": item_map}], "byName"),
            ov("Value #A", [{"id": "mappings", "value": red_state_map}], "byName"),
            ov("Value #B", [cell("auto"), {"id": "mappings", "value": spare_map}], "byName"),
            ov("Value #C", [cell("auto"), {"id": "custom.align", "value": "left"}, {"id": "mappings", "value": desc_map}], "byName"),
        ],
        sort=("item", False), key_width=130, widths={"Value #A": 90, "Value #B": 90})

    panels = [
        red_tbl,
        kpi("활성 사이트", "dispatcher site lease를 가진 사이트(jammy_dispatcher_lease_active, 간접 지표). DynamoDB lease holder·epoch 직접 지표는 미수집. lease 보유자가 없으면 '보유자 없음'.", 12,
            [tgt(site('max by (site) (jammy_dispatcher_lease_active == 1)'), "{{s}}", instant=True)], "none",
            th("text"), text_mode="name", no_value="보유자 없음", value_size=26),
        kpi("Standby(B) 인계 준비", "Site B 필수 구성요소가 모두 준비됐는지: instruction-api·operator-dashboard ready, PostgreSQL(db-b2) up, NATS(js-b1) up, A→B 스트림 source 4개, B 수용 여력 0% 이상(A 서비스 요청을 B 워커가 다 받을 수 있음). 6개가 모두 수집되고 정상일 때만 준비, 하나라도 없거나 비정상이면 미준비(누락을 준비로 보지 않는다). dispatcher 등 DR 대기 서비스는 failover 때 기동하므로 포함하지 않는다.", 18,
            standby_ready, "none", th("red", (1, "green")), mappings=[
                {"type": "value", "options": {"1": {"text": "준비", "color": "green", "index": 0},
                                              "0": {"text": "미준비", "color": "red", "index": 1}}}], no_value="No data"),
        kpi("RPO · PG (A→B)", "Site A primary(db-main)의 db_b2 복제 슬롯에 쌓인 미전송 WAL(bytes). 유휴 상태에서도 0 B로 유지되며, db-b2 지연·단절 시 증가한다. 1 MiB 미만 정상, 1 MiB 이상 노랑, 64 MiB 이상 빨강(Infra Health DB 기준).", 12,
            'max(pg_replication_slots_pg_wal_lsn_diff{job="postgres",db_node="db-main",slot_name="db_b2"})', "bytes", TH_LOW(1048576, 64 * 1048576), 0, no_value="No data", mappings=[{"type": "special", "options": {"match": "null", "result": {"text": "No data", "color": "#4A4A4A", "index": 0}}}]),
        kpi("RPO · JetStream (A→B)", "Site B js-b1 source 스트림 4개의 A 대비 밀린 메시지 수 최대값(건, 시간 단위 아님). 0 정상, 100 이상 노랑, 1000 이상 빨강(잠정, alert JetStreamConsumerLagRising 기준).", 18,
            'max(jetstream_stream_source_lag{job="nats",site="jammy-b"})', "suffix:건", TH_LOW(100, 1000), 0, no_value="No data", mappings=[{"type": "special", "options": {"match": "null", "result": {"text": "No data", "color": "#4A4A4A", "index": 0}}}]),
    ]
    panels[1]["gridPos"] = {"x": 12, "y": 0, "w": 6, "h": 4}
    panels[2]["gridPos"] = {"x": 18, "y": 0, "w": 6, "h": 4}
    panels[3]["gridPos"] = {"x": 12, "y": 4, "w": 6, "h": 4}
    panels[4]["gridPos"] = {"x": 18, "y": 4, "w": 6, "h": 4}

    # Site readiness matrix: rows site, columns component (C2 symbols, S-B1 expected states).
    def dep_state(d, label):
        spec0 = f'max by (site) (kube_deployment_spec_replicas{{{JS},deployment=~"jammy-platform-{d}"}} == 0) * 0'
        # replicas 0: "DR 대기" in normal mode, 0 (red) in failover mode where both sites' scaled-down services matter.
        e = (f'max by (site) (kube_deployment_status_replicas_ready{{{JS},deployment=~"jammy-platform-{d}"}} > bool 0 '
             f'and on (site, deployment) kube_deployment_spec_replicas{{{JS},deployment=~"jammy-platform-{d}"}} > 0) '
             f'or ({spec0} - 1 unless on () {B_ACTIVE}) or ({spec0} and on () {B_ACTIVE})')
        absent_b = f'label_replace({by_mode("vector(-1)", "vector(0)")}, "site", "jammy-b", "", "")'
        return tgt(bys(f'{e} or {absent_b}' if label in DR_STANDBY else e), label)
    comps = [("instruction-api", "instruction-api"), ("operator-dashboard", "op-dashboard"), ("dispatcher", "dispatcher"),
             ("ingest-a[12]", "ingest"), ("processor", "processor"), ("archiver-a[12]", "archiver"),
             ("portal-publisher", "portal-publisher"), ("portal-web", "portal-web")]
    tg = [dep_state(d, n) for d, n in comps]
    # Percent (x100) so the value never falls into the status mapping range 0.01-0.99.
    tg += [tgt(bys(f'label_replace({B_HEADROOM} * 100, "site", "jammy-b", "", "")'))]
    tg += [tgt(bys('min by (site) (pg_up{job="postgres"})')),
           tgt(bys('min by (site) (up{job="nats"})')),
           tgt(bys('min by (site) (up{job="garage"}) or label_replace(vector(-2), "site", "jammy-b", "", "")')),
           tgt('min by (s) (' + host_site('probe_success{job="blackbox_path"}') + ')')]
    worst = " or ".join(f'label_replace({n_minus_1(r, k)}, "k", "{r}{k}", "", "")' for r in ("cpu", "memory") for k in ("요청", "사용"))
    tg += [tgt(bys(f'label_replace(max({worst}) * 100, "site", "jammy-a", "", "")'))]
    names = [n for _, n in comps] + ["B 수용 여력", "PostgreSQL", "NATS", "Garage S3", "경로", "A N-1 점유"]
    rename = {chr(65 + i): n for i, n in enumerate(names)}
    dr_status_map = [
        {"type": "value", "options": {
            "1": {"text": "OK", "color": OK_BG, "index": 0},
            "0": {"text": "DOWN", "color": CRIT, "index": 1},
            "-1": {"text": "DR 대기", "color": STANDBY, "index": 2},
            "-2": {"text": "없음", "color": GREY, "index": 3}}},
        {"type": "range", "options": {"from": 0.01, "to": 0.99, "result": {"text": "일부", "color": WARN, "index": 4}}},
        {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "transparent", "index": 5}}},
    ]
    mtx = table("사이트 준비 상태 (구성요소 × 사이트)",
                "OK 동작(ready), DOWN 장애, DR 대기 = 지금 꺼져 있고 failover 때 Site B에서 기동, 없음 = 설계상 없음(Site B Garage). 평상시 Site B의 ingest·processor·archiver·publisher·portal-web·dispatcher는 DR 대기. failover 모드(Site B가 lease 보유 또는 B dispatcher replicas > 0)에서는 빠지거나 replicas 0인 칸이 DOWN. B 수용 여력 = Site B 워커 노드(app-b1·app-b2) 할당 가능 CPU·메모리에서 Site A jammy 요청 합(최근 1일 최대)을 뺀 남는 비율, CPU·메모리 중 작은 값. 0% 미만이면 B가 A 서비스를 다 못 올린다(빨강), 20% 미만 노랑. b1/b2의 jammy 밖 워크로드는 failover 때 내려가므로 계산·판정에서 제외. js-b2 VM은 설계상 꺼져 있어 표시하지 않는다. A N-1 점유 = CPU·메모리의 요청·사용 중 가장 큰 값. " + N1_DESC,
                (0, 8, 24, 5), tg, "s", rename, mappings=dr_status_map,
                overrides=[ov("s", [{"id": "displayName", "value": "사이트"}], "byName"),
                           ov("Value #I", [{"id": "unit", "value": "percent"}, {"id": "decimals", "value": 0},
                                           {"id": "thresholds", "value": th(CRIT, (0, WARN), (20, OK_BG))}], "byName"),
                           ov("Value #N", [{"id": "unit", "value": "percent"}, {"id": "decimals", "value": 0},
                                           {"id": "thresholds", "value": th(OK_BG, (80, WARN), (100, CRIT))}], "byName")],
                sort=("s", False), key_width=90, widths={f"Value #{chr(65 + i)}": 126 for i in range(len(names))})
    panels.append(mtx)

    tl = base("state-timeline", "리더·리스 위치", "dispatcher pod별 리더 여부(노드)와 Site B dispatcher. 파랑 = 리더(lease 보유), 회색 = 대기, 남색 = Site B dispatcher DR 대기(replicas 0, failover 때 기동). failover 후에는 Site B dispatcher pod가 리더 행으로 나타난다. 리더가 한 노드에서 계속 파랑이면 정상. lease epoch·holder 변경 이력은 미수집.",
              (0, 13, 8, 6),
              [tgt(site('max by (site, node) (jammy_dispatcher_is_leader)'), "{{s}} · {{node}}"),
               tgt('max(kube_deployment_spec_replicas{namespace="jammy",site="jammy-b",deployment="jammy-platform-dispatcher"} == 0) * 0 - 1', "Site B · dispatcher")],
              "short", thresholds=th(STANDBY, (0, "#4A4A4A"), (1, A_BLUE)),
              mappings=[{"type": "value", "options": {"1": {"text": "리더", "color": A_BLUE, "index": 0},
                                                       "0": {"text": "대기", "color": "#4A4A4A", "index": 1},
                                                       "-1": {"text": "DR 대기 (replicas 0)", "color": STANDBY, "index": 2}}}],
              lineWidth=0, fillOpacity=85)
    # Value mappings apply in state-timeline only with a fixed color mode (Grafana 13.3.2, verified in render).
    tl["fieldConfig"]["defaults"]["color"] = {"mode": "fixed", "fixedColor": "#808080"}
    tl["options"] = {"mergeValues": True, "showValue": "always", "alignValue": "center", "rowHeight": 0.8,
                     "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                     "tooltip": {"mode": "single", "sort": "none"}}
    panels.append(tl)

    panels.append(ts("WAN 경로 RTT", "관측 서버(jammy-obs)에서 각 사이트 호스트까지 ICMP RTT(ms). A↔B 직접 경로와 AWS SQS 도달성은 미수집.",
                     (8, 13, 9, 11),
                     [tgt('max by (hostname, zone) (probe_icmp_duration_seconds{job="blackbox_path",phase="rtt"}) * 1000', "{{zone}}·{{hostname}}")],
                     "ms"))

    path_tl = base("state-timeline", "경로 상태", "관측 서버(jammy-obs)에서 각 사이트 호스트까지 ICMP 도달 이력. 초록(정상), 빨강(장애).", (0, 19, 8, 5),
                   [tgt('label_replace(label_replace(max by (path) (probe_success{job="blackbox_path",path=~"obs->(.*)"}), "dst", "A·$1", "path", "obs->jammy-(.*)"), "dst", "B·$1", "path", "obs->jammy-(b[12])")', "{{dst}}")],
                   "short", thresholds=th("red", (0.5, "yellow"), (1, "green")),
                   mappings=[{"type": "value", "options": {"1": {"text": "정상", "color": "green", "index": 0}, "0": {"text": "DOWN", "color": "red", "index": 1}}},
                             {"type": "range", "options": {"from": 0.01, "to": 0.99, "result": {"text": "일부", "color": "yellow", "index": 2}}}])
    path_tl["fieldConfig"]["defaults"]["custom"] = {"lineWidth": 0, "fillOpacity": 85}
    path_tl["options"] = {"mergeValues": True, "showValue": "never", "alignValue": "left", "rowHeight": 0.8,
                          "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                          "tooltip": {"mode": "single", "sort": "none"}}
    panels.append(path_tl)

    panels.append(bars(
        "복제·백업 유입/처리 비율 (15분)",
        "15분 유입 ÷ 처리. 100% 부근이 정상, 102% 넘게 지속되면 뒤처진다. 유휴 = 유입이 거의 없음, ∞ = 들어오는데 처리 0. "
        "A→B 스트림: A control·evt 게시 ÷ B 게시(source lag이 쌓인다). WAL 재생: db-main WAL 생성 bytes ÷ standby별 재생(lsn_diff가 쌓인다, "
        "failover 때 손실·지연). WAL 아카이브: WAL 생성 ÷ 아카이브 세그먼트×16 MiB(primary pg_wal이 쌓이고 복구 가능 시점이 늦어진다).",
        (17, 13, 7, 11),
        [tgt(f'label_replace({ratio15(i, o, f)}, "stage", "{n}", "", "")', "{{stage}}", instant=True)
         for n, (i, o, f, g) in stages("").items() if g == "dr"],
        "percentunit", th("green", (RATIO_CRIT, "red")), 1, vmax=1.5))
    panels[-1]["fieldConfig"]["defaults"]["mappings"] = RATIO_MAPPINGS

    slot_wal = ('max by (slot_name) (pg_replication_slots_pg_wal_lsn_diff{job="postgres",db_node="db-main",'
                'slot_name=~"db_a1|db_a2|db_b2"})')
    slot_panel = ts("PG 복제 슬롯 미전송 WAL",
                    "db-main의 복제 슬롯별 미전송 WAL(bytes). 위험선 32 GiB(db-main /var/lib/postgresql 여유 공간 기준), 표시 하한 1 MiB. "
                    "standby가 끊기면 슬롯이 WAL을 붙잡아 primary 디스크가 찬다.",
                    (0, 0, 24, 6),
                    [tgt(slot_wal, "A·slot {{slot_name}}")], "bytes")
    slot_panel["fieldConfig"]["defaults"]["min"] = 0
    slot_panel["fieldConfig"]["defaults"]["thresholds"] = th("transparent", (32 * 1024**3, "#C4162A"))
    slot_panel["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "dashed"}
    slot_panel["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = 1048576
    MOVED_INFRA.append(slot_panel)
    return panels


# =================================================================== Fleet Overview
FLEET_UID = "jammy-fleet-overview"
SV_UID, INFRA_UID, DR_UID = "jammy-service-health", "jammy-infra-optimal", "jammy-dr-ha"
SITE_A_Q, SITE_B_Q = SITE_A_RE.replace("|", "%7C"), SITE_B_RE.replace("|", "%7C")


def uid_link(title, uid, extra=""):
    return {"title": title, "targetBlank": False, "url": f"/d/{uid}/?${{__url_time_range}}{extra}"}


def text_tile(title, desc, pos, state, parts, tmpl, uid, fixups=(), size=20):
    """Stat tile whose text is built from labels: state 0 ok / 1 watch / 2 danger sets the colour (quiet when 0).

    parts: (label, single-sample expr) pairs joined with '~' and shaped by tmpl ('${1}/${2}'); the same trick as the
    Infra Health tiles. fixups: (regex, replacement) pairs applied before tmpl (e.g. a short 'no primary' text).
    """
    e = f"({state})"
    for lb, pe in parts:
        e += f' + on () group_left ({lb}) (count_values("{lb}", ({pe})) * 0)'
    e = f'label_join({e}, "t", "~", {", ".join(chr(34) + lb + chr(34) for lb, _ in parts)})'
    for rx, rep in fixups:
        e = f'label_replace({e}, "t", "{rep}", "t", "{rx}")'
    e = f'label_replace({e}, "t", "{tmpl}", "t", "{"~".join(["(.*)"] * len(parts))}")'
    return stat(title, desc, pos, [tgt(e, "{{t}}", instant=True)], "none", th("transparent", (1, WARN), (2, CRIT)), 0,
                color_mode="background_solid", text_mode="name", value_size=size, title_size=13,
                links=[uid_link(f"{title} 상세", uid)] if uid else None)


# Alert names per layer (disjoint, so a firing alert colours exactly one layer tile). Anything not listed here still
# counts in the banner. DR 준비 turns yellow for db, nats and net alerts on Site B.
LAYER_RE = {
    "in": "IngestQuarantineFailures|IngestHighLatency|IngestHighRejectedRate|IngestInflightHigh|HighHttp.*|Instruction.*",
    "bal": "IngestIngressAcceptanceDrop",
    "router": "SiteRouterUnreachable|RouterProbe.*|GwOnRouter2|Wg2OnTailscale|FailoverStale",
    "proc": "Processor.*|Dispatcher.*",
    "arch": "Archiver.*",
    "fresh": "Portal.*|AppMetrics.*",
    "targets": "InstanceDown|ClusterTargetDown|VMAgent.*|.*ExporterDown|.*MetricsMissing",
    "nats": "JetStream(NodesDegraded|QuorumLost|Consumer.*|RawBacklogHigh|RawMetricsMissing|Leafnode.*|Source.*|QuarantineNotEmpty)|Nats.*",
    "db": "Postgres(Down|Exporter.*|Metrics.*|Node.*|Connections.*|ReplicationSlot.*)|Replica.*|Replication.*|MultiplePrimaries",
    "store": "JetStream(Storage|StreamStorage).*|DataVm(Disk|Inode)Low|Host(Disk|Inode)Low|HubDiskLow|K8s(Pvc|NodeFilesystem).*|Garage.*|VictoriaMetricsReadOnly",
    "k8s": "Node(NotReady|Pressure)|K8sNodeMemoryHigh|K3s.*|Pod.*|Scheduler.*|ControlPlane.*|Etcd.*|Cluster.*",
    "net": "Path.*|SiteNetwork.*|SiteProbe.*|SiteTelemetry.*|SiteMetrics.*|Bond.*",
    "backup": "PgBackRest.*|PostgresWalArchive.*",
}
ALERT_KO = {
    "ReplicationSlotInactive": "복제 슬롯 비활성", "ReplicationSlotWalRetained": "복제 슬롯 WAL 적체", "ReplicationLagHigh": "복제 지연",
    "ReplicaNotStreaming": "복제 끊김", "ReplicaBNotStreaming": "B 복제 끊김", "ReplicaBReplayBacklogHigh": "B 반영 지연",
    "PostgresDown": "PG 중단", "MultiplePrimaries": "primary 중복", "PostgresConnectionsHigh": "PG 연결 많음",
    "PostgresReplicationSlotWalCritical": "복제 슬롯 WAL 위험", "JetStreamNodesDegraded": "NATS 노드 이탈",
    "JetStreamQuorumLost": "NATS quorum 상실", "JetStreamConsumerLagRising": "NATS 적체 증가",
    "JetStreamConsumerStalled": "NATS consumer 정지", "JetStreamSourceLagHigh": "A→B 미러 지연",
    "JetStreamSourceStalled": "A→B 미러 정지", "NatsSlowConsumers": "NATS 느린 consumer", "GarageDown": "Garage 중단",
    "HostDiskLow": "디스크 부족", "DataVmDiskLow": "데이터 VM 디스크 부족", "NodeNotReady": "노드 NotReady",
    "PodCrashLoopBackOff": "Pod CrashLoop", "PodNotStarted": "Pod 미기동", "PodRunningNotReady": "Pod 준비 안 됨",
    "PodRestartsHigh": "Pod 재시작 많음", "PathProbeDown": "경로 probe 실패", "Wg2OnTailscale": "wg2 → tailscale 우회",
    "GwOnRouter2": "router2 우회", "SiteRouterUnreachable": "공유기 접속 불가", "RouterProbeMissing": "공유기 probe 없음", "RouterProbeStale": "공유기 probe 멈춤", "FailoverStale": "failover 상태 오래됨", "IngestIngressAcceptanceDrop": "수신 한쪽 급감", "PgBackRestBackupStale": "백업 오래됨",
    "PgBackRestBackupFailed": "백업 실패", "IngestHighLatency": "ingest 응답 지연", "ProcessorLagHigh": "processor 지연",
    "PortalPublishStalled": "portal 발행 정지", "ArchiverDeadLetter": "archiver dead letter",
}


def a_sel(layers, extra=""):
    rx = "|".join(f"({LAYER_RE[l]})" for l in layers)
    return f'ALERTS{{alertstate="firing",alertname=~"{rx}"{extra}'


def cause_vec(sel):
    """Single series {ac, ast, at} describing the worst firing alert in sel (a selector missing its closing brace);
    a label-free zero when nothing fires, so the join never drops the tile."""
    w = f'({sel},severity="critical"}} * 2 or {sel},severity!="critical"}})'
    v = f'topk(1, {w})'
    v = f'label_replace({v}, "ac", "$1", "alertname", "(.*)")'
    for name, ko in ALERT_KO.items():
        v = f'label_replace({v}, "ac", "{ko}", "alertname", "{name}")'
    for rx, txt in (("jammy-(a|main|a1|a2)", "Site A"), ("jammy-b.*", "Site B"), ("jammy-obs", "관측")):
        v = f'label_replace({v}, "ast", "{txt}", "site", "{rx}")'
    for lbl, rx in (("instance", "(.*)"), ("node", "(.+)"), ("db_node", "(.+)"), ("stream_name", "(.+)"), ("pod", "(.+)")):
        v = f'label_replace({v}, "at", "$1", "{lbl}", "{rx}")'
    empty = 'label_replace(label_replace(label_replace(vector(0), "ac", "", "", ""), "ast", "", "", ""), "at", "", "", "")'
    return f'(({v}) * 0 or ({empty} unless on () {sel}}}))'


def alert_state(sel, cap=2):
    c = f'(count({sel},severity="critical"}}) or vector(0))'
    w = f'(count({sel},severity!="critical"}}) or vector(0))'
    return f'clamp_max((({c}) > bool 0) * {cap} + (({w}) > bool 0), {cap})'


def alert_tile(title, desc, pos, state, parts, tmpl, uid, sel, fixups=(), keep=(), size=20, cap=2, atmpl="{ast} {ac}", fold=False, thresholds=None, board=False):
    """Layer tile: state from the metric plus the worst firing alert of the layer, text with the cause when one fires.

    board=True is the Fleet Overview traffic light: green 0, yellow 1, red 2, grey when the metric returns nothing ('No data').
    Labels are joined as parts..., keep..., ac, ast, at with '~'. fixups are full regexes over that string.
    atmpl uses {ac} {ast} {at}; tmpl shapes the healthy text from the parts and keep labels.
    """
    n = len(parts) + len(keep)
    if board:  # a missing metric becomes -10 / -1 (grey 'No data'), never a green 0
        state = f'(({state}) or on () vector(-10))'
        parts = [(lb, f'({pe}) or on () vector(-1)') for lb, pe in parts]
        fixups = [("(.*~)?-1(~.*)?", "No data")] + list(fixups)
    # worse of value state and alert state (a sum would turn value-yellow + alert-yellow into red)
    e = state if fold else f'clamp_min(({state}), scalar({alert_state(sel, cap)}))'
    for lb, pe in parts:
        e += f' + on () group_left ({lb}) (count_values("{lb}", ({pe})) * 0)'
    e += f' + on () group_left (ac, ast, at) {cause_vec(sel)}'
    labels = [lb for lb, _ in parts] + list(keep) + ["ac", "ast", "at"]
    e = f'label_join({e}, "t", "~", {", ".join(chr(34) + x + chr(34) for x in labels)})'
    for rx, rep in fixups:
        e = f'label_replace({e}, "t", "{rep}", "t", "{rx}")'
    pre = "~".join(["(.*)"] * n)
    cause = atmpl.replace("{ac}", f"${{{n + 1}}}").replace("{ast}", f"${{{n + 2}}}").replace("{at}", f"${{{n + 3}}}")
    e = f'label_replace({e}, "t", "{cause}", "t", "{pre}~(.+)~(.*)~(.*)")'
    e = f'label_replace({e}, "t", "{tmpl}", "t", "{pre}~~~")'
    if board:
        thresholds = thresholds or th(GREY, (0, GREEN_C), (1, WARN), (2, CRIT))
    return stat(title, desc, pos, [tgt(e, "{{t}}", instant=True)], "none", thresholds or th("transparent", (1, WARN), (2, CRIT)), 0,
                color_mode="background_solid", text_mode="name", value_size=size, title_size=13, no_value="No data",
                links=[uid_link(f"{title} 상세", uid)] if uid else None)


# =================================================================== 구성요소 생존 (own dashboard + one Fleet Overview chip)
COMP_UID = "jammy-fleet-components"
ALIVE_RULE = (" 칸 하나 = 구성요소 하나(합계로 묶지 않는다). 초록 = 살아있음, 빨강 = 죽음(up 0 · 기대한 pod 수보다 적음 · DB/NATS 자체 점검 실패), "
              "회색 = 데이터 없음(조회 결과가 없으면 절대 초록이 아니다). 누르면 관련 대시보드로 간다.")
GREEN_OK = th(GREY, (0, GREEN_C), (1, CRIT))
# the board's component names; the cells and the Fleet Overview chip both read these, so they cannot drift apart
HOST_A, HOST_B = ("jammy-main", "jammy-a1", "jammy-a2"), ("jammy-b1", "jammy-b2")
VM_A, VM_B = ("js-main", "js-a1", "js-a2", "db-main", "db-a1", "db-a2", "s3-main"), ("js-b1", "db-b2")
NATS_A, NATS_B, DB_A, DB_B = ("js-main", "js-a1", "js-a2"), ("js-b1",), ("db-main", "db-a1", "db-a2"), ("db-b2",)
K3S_A, K3S_B = ("app-main", "app-a1", "app-a2", "cp-main", "cp-a1", "cp-a2"), ("app-b1", "app-b2", "cp-b2")
SVC_A_NODE, SVC_A = ("ingest-a1", "ingest-a2", "archiver-a1", "archiver-a2"), ("processor", "dispatcher", "instruction-api", "portal-web", "portal-publisher", "operator-dashboard")
SVC_B = ("ingest-b", "instruction-api", "operator-dashboard")
# Names with a space wrap onto two lines inside a narrow cell instead of being cut.
OBS = (("Victoria Metrics", "victoriametrics"), ("vmagent", "vmagent"), ("vmalert", "vmalert"), ("Alert manager", "alertmanager"),
       ("Grafana", "grafana"), ("Victoria Logs", "victorialogs"), ("Tempo", "tempo"))
COLLECT_SITE = {"A": ("vm", "vmagent-a1", "vmagent-a2"), "B": ("vm", "vmagent-b1", "vmagent-b2")}
COLLECT = tuple(dict.fromkeys(n for names in COLLECT_SITE.values() for n in names))


def alive_state(sel, ok=None):
    """-1 no series, 0 alive, 1 down. ok = an extra self-check (single value, 1 when healthy) that turns an up exporter red."""
    mn = f"min(up{{{sel}}})"
    e = f"(1 - {mn}) or vector(-1)"
    if ok:
        e = f"clamp_max(({e}) + ((({mn}) == bool 1) * (1 - ({ok} or vector(0))) or vector(0)), 1)"
    return e


def c_one(name, sel, ok=None):
    return tgt(alive_state(sel, ok), name, instant=True)


def c_db(node, st):
    sel = f'job="postgres",db_node="{node}",site="{st}"'
    ok = f'max(pg_up{{db_node="{node}",site="{st}"}} == bool 1)'
    role = f'(max(pg_replication_is_replica{{db_node="{node}",site="{st}"}}) or vector(-1))'
    e = f'({alive_state(sel, ok)}) + on () group_left (r) (count_values("r", {role}) * 0)'
    for r, txt in (("0", "primary"), ("1", "standby"), ("-1", "")):
        e = f'label_replace({e}, "t", "{(node + " " + txt).strip()}", "r", "{r}")'
    return tgt(e, "{{t}}", instant=True)


def c_nats(node, st):
    return c_one(node, f'job="nats",nats_server="{node}",site="{st}"', f'max(gnatsd_healthz_status{{nats_server="{node}",site="{st}"}} == bool 0)')


def c_svc(name, comp, st, counts=True, dr=False):
    """App service: alive pods vs wanted replicas (kube-state spec). A pod that vanished is red, not hidden; replicas 0 = grey."""
    L = f'up{{job="jammy",namespace="jammy",component="{comp}",site="{st}"}}'
    spec = f'kube_deployment_spec_replicas{{namespace="jammy",deployment="jammy-platform-{comp}",site="{st}"}}'
    T = f"(max({spec}) or count({L}))"
    M = f"(count({L} == 1) or vector(0))"
    S = f"((({M}) < bool ({T})) * (({T}) > bool 0) - (({T}) == bool 0))"
    if not counts:
        return tgt(f"({S}) or vector(-1)", name, instant=True)
    full = f'({S}) + on () group_left (m) (count_values("m", {M}) * 0) + on () group_left (n) (count_values("n", {T}) * 0)'
    full = f'label_join({full}, "t", "~", "m", "n")'
    if dr:
        full = f'label_replace({full}, "t", "{name} DR 대기", "t", "(.*)~0")'
    full = f'label_replace({full}, "t", "{name} ${{1}}/${{2}}", "t", "(.*)~(.*)")'
    grey = f'label_replace(vector(-1), "t", "{name}", "", "")'
    return tgt(f"{full} or ({grey} unless on () {full})", "{{t}}", instant=True)


def components():
    """The board's groups in reading order: (key, title, desc, cells, uid)."""
    k3s = lambda nodes: [c_one(n, f'job=~"kubelet|cadvisor",node="{n}"') for n in nodes]
    ksm = lambda st: c_one("kube-state-metrics", f'job="kube-state-metrics",site="{st}"')
    host = lambda hs: [c_one(h, f'job="node",site="{h}"') for h in hs]
    vm = lambda vs, st: [c_one(v, f'job="node_datavm",node="{v}",site="{st}"') for v in vs]
    return [
        ("a-app", "A 앱 서비스", "Site A 앱 서비스. ingest·archiver는 노드마다 칸 하나, 나머지는 서비스마다 칸 하나에 '살아있는 pod/있어야 할 pod'(kube-state의 replica 수 기준)를 적는다. 한 pod라도 죽거나 사라지면 빨강.",
         [c_svc(n, n, "jammy-a", counts=False) for n in SVC_A_NODE] + [c_svc(n, n, "jammy-a") for n in SVC_A], SV_UID),
        ("a-nats", "A NATS", "Site A NATS JetStream 서버. exporter가 살아있고 서버 자체 점검(healthz)이 정상이어야 초록.",
         [c_nats(n, "jammy-a") for n in NATS_A], INFRA_UID),
        ("a-db", "A DB", "Site A PostgreSQL. exporter가 살아있고 DB 접속(pg_up)이 되어야 초록. 글자의 primary·standby는 지금 역할.",
         [c_db(n, "jammy-a") for n in DB_A], DR_UID),
        ("a-store", "A 저장소·시험", "S3 저장소 Garage와 시험 설비 solarsim.",
         [c_one("Garage", 'job="garage",site="jammy-a"'), c_one("solarsim", 'job="solarsim"')], INFRA_UID),
        ("a-host", "A 서버·VM", "Site A 호스트(jammy-main·a1·a2)와 VM(js·db·s3).", host(HOST_A) + vm(VM_A, "jammy-a"), INFRA_UID),
        ("a-k3s", "A k3s", "Site A k3s 노드(kubelet·cadvisor 둘 다 살아있어야 초록)와 kube-state-metrics.", k3s(K3S_A) + [ksm("jammy-a")], DETAIL_UID),
        ("b-app", "B 앱 서비스", "Site B(DR 대기) 앱 서비스. replica 수가 0인 평상시 대기 상태는 오류가 아니라 회색 'DR 대기'다.",
         [c_svc(n, n, "jammy-b", dr=True) for n in SVC_B], SV_UID),
        ("b-nd", "B NATS·DB", "Site B NATS(js-b1)와 DB(db-b2).", [c_nats(n, "jammy-b") for n in NATS_B] + [c_db(n, "jammy-b") for n in DB_B], DR_UID),
        ("b-host", "B 서버·VM", "Site B 호스트(jammy-b1·b2)와 VM(js-b1·db-b2).", host(HOST_B) + vm(VM_B, "jammy-b"), INFRA_UID),
        ("b-k3s", "B k3s", "Site B k3s 노드와 kube-state-metrics.", k3s(K3S_B) + [ksm("jammy-b")], DETAIL_UID),
        ("obs", "관측 서버·사이트 수집기", "관측 서버(jammy-obs)의 수집·저장·알람·화면 구성요소와 호스트, 그리고 각 사이트의 수집기(job vm: vm, A는 vmagent-a1·a2, B는 vmagent-b1·b2, 앞 글자는 사이트).",
         [c_one(n, f'job="{j}"') for n, j in OBS] + [c_one("jammy-obs 호스트", 'job="node",site="jammy-obs"')]
         + [c_one(f"{s_} {n}", f'job="vm",target="{n}",site="jammy-{s_.lower()}"') for s_ in ("A", "B") for n in COLLECT_SITE[s_]], INFRA_UID),
    ]


def alive_group(title, desc, pos, cells, uid, size=14):
    return stat(title, desc + ALIVE_RULE, pos, cells, "none", GREEN_OK, 0, color_mode="background_solid", text_mode="name",
                value_size=size, title_size=13, no_value="No data", links=[uid_link(f"{title} 상세", uid)])


def comp_chip(pos, size=18):
    """Fleet Overview chip: alive/total over the board's cells, same rules as each cell.

    The board has one query per cell (62); joined they pass the server's 16 KB query limit, so the chip asks per kind
    of cell (one query for all hosts, one for all pods ...). Per state: alive A, down D, deliberately grey (replicas 0,
    'DR 대기') W; a cell with no series at all is no data, M = cells - present. Counted N = cells - W: a 'DR 대기' cell
    is not a component that should be up, so it is not in the total. The four numbers are packed into one label
    w = 1DDMMNNAA (two digits each, so fewer than 100 cells), shaped by label_replace; the colour comes from the text.
    """
    cells = [c for g in components() for c in g[3]]
    n_all = len(cells)
    assert n_all < 100
    rx = "|".join
    cl = lambda x, src, rep="$1": f'label_replace({x}, "c", "{rep}", "{src}", "(.*)")'
    plain = lambda sel, by, rep="$1": cl(f"(1 - min by ({by}) (up{{{sel}}}))", by, rep)
    one = lambda sel, name: f'label_replace((1 - min(up{{{sel}}})), "c", "{name}", "", "")'
    ksm = ('label_replace(label_replace((1 - min by (site) (up{job="kube-state-metrics",site=~"jammy-a|jammy-b"})), "c", "A kube-state-metrics", "site", "jammy-a"), '
           '"c", "B kube-state-metrics", "site", "jammy-b")')

    def checked(job, by, ok_metric, st, names):
        """exporter up and the self-check healthy (same as the cell's alive_state with ok)."""
        m = f'min by ({by}) (up{{job="{job}",site="{st}",{by}=~"{rx(names)}"}})'
        ok = f'max by ({by}) ({ok_metric}{{site="{st}",{by}=~"{rx(names)}"}} == bool {0 if job == "nats" else 1})'
        return cl(f"clamp_max((1 - {m}) + ({m} == bool 1) * (1 - ({ok} or {m} * 0)), 1)", by)

    def svc(st, names, pre=""):
        """alive pods vs wanted replicas per component; -1 when replicas are 0."""
        comp = rx(names)
        L = f'up{{job="jammy",namespace="jammy",component=~"{comp}",site="{st}"}}'
        spec = f'label_replace(kube_deployment_spec_replicas{{namespace="jammy",deployment=~"jammy-platform-({comp})",site="{st}"}}, "component", "$1", "deployment", "jammy-platform-(.*)")'
        T = f"(max by (component) ({spec}) or count by (component) ({L}))"
        M = f"(count by (component) ({L} == 1) or {T} * 0)"
        return cl(f"((({M}) < bool ({T})) - (({T}) == bool 0))", "component", f"{pre}$1")

    groups = [
        plain(f'job="node",site=~"{rx(HOST_A + HOST_B + ("jammy-obs",))}"', "site"),
        plain(f'job=~"kubelet|cadvisor",node=~"{rx(K3S_A + K3S_B)}"', "node"),
        ksm,
        plain(f'job="node_datavm",site="jammy-a",node=~"{rx(VM_A)}"', "node"),
        plain(f'job="node_datavm",site="jammy-b",node=~"{rx(VM_B)}"', "node"),
        plain(f'job=~"{rx(j for _, j in OBS)}"', "job"),
        f'label_join((1 - min by (site, target) (up{{job="vm",target=~"{rx(COLLECT)}",site=~"jammy-a|jammy-b"}})), "c", " ", "site", "target")',
        one('job="garage",site="jammy-a"', "Garage"), one('job="solarsim"', "solarsim"),
        checked("nats", "nats_server", "gnatsd_healthz_status", "jammy-a", NATS_A), checked("nats", "nats_server", "gnatsd_healthz_status", "jammy-b", NATS_B),
        checked("postgres", "db_node", "pg_up", "jammy-a", DB_A), checked("postgres", "db_node", "pg_up", "jammy-b", DB_B),
        svc("jammy-a", SVC_A_NODE + SVC_A), svc("jammy-b", SVC_B, "B "),
    ]
    assert sum(1 for _ in groups) == 15
    U = " or ".join(f"({g})" for g in groups)
    # state -> weight (state 0 alive: +A, -M; 1 down: +D, -M; -1 deliberately grey: -N, -M); the constants start N and M at all cells
    lk = " or ".join(f'label_replace(vector({v}), "s", "{k}", "", "")' for k, v in (("0", 1 - 10000), ("1", 1000000 - 10000), ("-1", -100 - 10000)))
    T = f'(100000000 + {n_all * 10100} + (sum(count_values("s", {U}) * on (s) ({lk})) or vector(0)))'
    # first dead component: group order, then the server's own order inside a group; the fallback (-1) keeps the join alive when nothing is down
    X = " or ".join(f"((({g}) == 1) * {1000 - i})" for i, g in enumerate(groups))
    dead = f'(topk(1, {X} or label_replace(vector(-1), "c", "", "", "")) * 0)'
    e = f'(count_values("w", {T}) * 0) + on () group_left (c) {dead}'
    e = f'label_join({e}, "t", "~", "w", "c")'
    num = r"(?:0([0-9])|([1-9][0-9]))"
    for rx_, rep in (
            (r"101[0-9]{6}~(.+)", "${1} 죽음"),
            (r"1(?:0([0-9])|([1-9][0-9]))[0-9]{6}~(.+)", "${3} 등 ${1}${2}건 죽음"),
            (f"10000{num}{num}~", "${3}${4}/${1}${2}"),
            (f"100{num}{num}{num}~", "${5}${6}/${3}${4} · 자료 없음 ${1}${2}")):
        e = f'label_replace({e}, "t", "{rep}", "t", "{rx_}")'
    desc = ("구성요소 생존 칸 전체(관측 서버·사이트 수집기 포함)의 살아있는 수 / 확인하는 수. 모두 살아있으면 초록, 죽은 것이 있으면 빨강(첫 번째 이름과 개수), "
            "죽은 것은 없는데 데이터가 없는 칸이 있으면 회색. 구성요소 생존 보드의 칸과 같은 규칙이다. replica 0 'DR 대기' 칸은 죽은 게 아니라서 합계에도 넣지 않는다. 누르면 Fleet Components(구성요소 생존) 대시보드.")
    return stat("구성요소", desc, pos, [tgt(e, "{{t}}", instant=True)], "none", th(GREY, (0, GREEN_C)), 0,
                color_mode="background_solid", text_mode="name", value_size=size, title_size=13, no_value="No data",
                overrides=[color_ov(".*죽음.*", CRIT), color_ov(".*자료 없음.*", GREY)],
                links=[uid_link("구성요소 생존 상세", COMP_UID)])


def fleet_components():
    """01-2. Fleet Components (구성요소 생존): the whole board, one cell per component, larger cells than the old Fleet Overview strip."""
    global _ids
    _ids = iter(range(1, 100))
    panels = [{"id": next(_ids), "type": "text", "title": "", "gridPos": {"x": 0, "y": 0, "w": 24, "h": 2}, "transparent": True,
               "options": {"mode": "markdown", "content": "**구성요소 생존** · 칸 하나 = 구성요소 하나 · 초록 살아있음 / 빨강 죽음 / 회색 데이터 없음 · 앱 서비스 칸의 숫자 = 살아있는 pod / 있어야 할 pod"}}]
    g = {k: (t, d, c, u) for k, t, d, c, u in components()}
    layout = {  # key: (x, y, w, h)
        "a-app": (0, 2, 11, 6), "a-nats": (11, 2, 4, 6), "a-db": (15, 2, 5, 6), "a-store": (20, 2, 4, 6),
        "a-host": (0, 8, 12, 5), "a-k3s": (12, 8, 12, 5),
        "b-app": (0, 13, 7, 5), "b-nd": (7, 13, 4, 5), "b-host": (11, 13, 5, 5), "b-k3s": (16, 13, 8, 5),
        "obs": (0, 18, 24, 5)}
    for k, pos in layout.items():
        t, d, c, u = g[k]
        panels.append(alive_group(t, d, pos, c, u, size=14 if k == "obs" else 16))  # 14 cells in the obs row
    return panels


def fleet_overview():
    """Fleet Overview v3 (SPEC-fleet-v3-1214): traffic-light board (green/yellow/red/grey) first, trends second."""
    global _ids
    infra_optimal()  # fills INFRA_TILE_EXPR
    _ids = iter(range(1, 100))
    allsite = lambda e: e.replace("$site", SITE_ALL_RE)
    ALL = 'ALERTS{alertstate="firing",alertname!="Watchdog"'
    crit = f'(count({ALL},severity="critical"}}) or vector(0))'
    warn = f'(count({ALL},severity!="critical"}}) or vector(0))'
    tot = f'({crit} + {warn})'
    state = f'clamp_max((({crit}) > bool 0) * 2 + (({warn}) > bool 0), 2)'
    SA, SB = ',site!~"jammy-b.*"', ',site=~"jammy-b.*"'   # alerts without a site label colour the Site A row
    RULE = (" 색: 초록 = 정상, 노랑 = 값이 주의선을 넘었거나 이 부분에 알람이 울림(글자가 알람 원인으로 바뀐다), 빨강 = 위험선을 넘었거나 critical 알람, "
            "회색 = 데이터 없음(조회 결과가 없으면 절대 초록이 아니다).")
    panels = []

    # ---- row 1: banner
    banner = alert_tile(
        "전체 상태", "지금 울리는 알람(Watchdog 제외, 어느 부분에도 안 속한 알람 포함)으로 정한 전체 상태. 초록 = 알람 없음, 노랑 = warning만 있음, 빨강 = critical 있음. 글자는 가장 심각한 알람의 사이트·대상·원인이다. 아래 칸 색은 칸마다 값과 알람을 따로 본다. 누르면 '지금 울리는 알람' 표로 간다.",
        (0, 0, 24, 3), "vector(0)", [("s", state), ("a", tot), ("c", crit)], "${1}", FLEET_UID, ALL, size=30, board=True, fixups=[
            ("2~(.*)~(.*)~(.+)~(.*)~(.*)", "장애 ${1}건 · ${4} · ${5} ${3}"),
            ("1~(.*)~(.*)~(.+)~(.*)~(.*)", "주의 ${1}건 · ${4} · ${5} ${3}"),
            ("0~.*", "전체 정상")])
    panels.append(banner)

    # ---- rows 2-3: the board. label cell (w1) + chips per row (Row A: 10 chips, Row B: 9 chips)
    def label(text, y):
        return {"id": next(_ids), "type": "text", "title": "", "gridPos": {"x": 0, "y": y, "w": 1, "h": 3}, "transparent": True,
                "options": {"mode": "markdown", "content": text}}
    # A w2 chip shows about 2 Hangul in its title, so w2 columns carry only short titles.
    # Row A shrank NATS (3->2) and 공유기 (3->2) to make room for Site A 수집 (w=2).
    xa = [(1, 2), (3, 3), (6, 3), (9, 2), (11, 2), (13, 3), (16, 2), (18, 2), (20, 2), (22, 2)]
    xb = [(1, 2), (3, 3), (6, 3), (9, 3), (12, 2), (14, 3), (17, 2), (19, 3), (22, 2)]

    def chip(i, row_y, title, desc, state_, parts, tmpl, uid, layers, sa, **kw):
        x, w = (xa if row_y == ya else xb)[i]
        return alert_tile(title, desc + RULE, (x, row_y, w, 3), state_, parts, tmpl, uid, a_sel(layers, sa), size=18, board=True, atmpl="{ac}", **kw)

    ing = lambda s: f'{http_}_count{{service="ingest",http_route="/v1/batches",http_request_method="POST",http_response_status_code="202",site="{s}"}}'
    http_ = "http_server_request_duration_seconds"
    rate = lambda s: f'sum(rate({ing(s)}[5m])) * 60'
    rate_b = f'({rate("jammy-b")} or 0 * max(up{{job="jammy",site="jammy-b",pod=~"jammy-platform-ingest-b.*"}} == 1))'
    err = lambda s: (f'((sum(rate({http_}_count{{service="ingest",site="{s}",http_response_status_code=~"5.."}}[5m])) or sum(rate({http_}_count{{service="ingest",site="{s}"}}[5m])) * 0) '
                     f'/ sum(rate({http_}_count{{service="ingest",site="{s}"}}[5m])) or vector(0))')
    lag = lambda s: f'max(max_over_time(jammy_processor_lag_seconds{{site="{s}"}}[1m]))'
    arch_sel = 'job="nats",consumer_name="archiver",site="jammy-a"'
    drain_a = (f'max(clamp_max(max by (site, stream_name, consumer_name) (last_over_time(jetstream_consumer_num_pending{{{arch_sel}}}[2m])) '
               f'/ clamp_min(max by (site, stream_name, consumer_name) (rate(jetstream_consumer_ack_floor_consumer_seq{{{arch_sel}}}[5m])), 0.01), 3600))')
    fresh = 'time() - max(jammy_portal_publish_last_minute_seconds{site="jammy-a"})'
    fresh_g = f'({fresh}) and on () (time() - max(timestamp(jammy_portal_publish_last_minute_seconds{{site="jammy-a"}})) < 300)'
    nats = lambda s, ok: (f'count(gnatsd_healthz_status{{job="nats",site="{s}"}} == 0) or vector(0)' if ok
                          else f'count(last_over_time(gnatsd_healthz_status{{job="nats",site="{s}"}}[1d]))')
    prim = 'count(pg_up{job="postgres"} == 1 and on (db_node) (pg_replication_is_replica{job="postgres"} == 0)) or vector(0)'
    sync = 'count(max by (application_name) (pg_stat_replication_pg_wal_lsn_diff{job="postgres",state="streaming",application_name=~"db_a[12]"})) or vector(0)'
    asyn = 'count(max by (application_name) (pg_stat_replication_pg_wal_lsn_diff{job="postgres",state="streaming",application_name="db_b2"})) or vector(0)'
    nodes = lambda s, ok: (f'count(max by (node) (kube_node_status_condition{{condition="Ready",status="true",site="{s}"}} == 1)) or vector(0)' if ok
                           else f'count(max by (node) (kube_node_info{{site="{s}"}}))')
    unav = lambda s: f'count(kube_deployment_status_replicas_unavailable{{site="{s}"}} > 0) or vector(0)'
    lvl = lambda v, w_, c_: f'(({v}) >= bool {w_}) + (({v}) >= bool {c_})'

    rt = 'max by (router) (jammy_router_probe_success)'
    rt_m, rt_n = f'count({rt} == 1) or vector(0)', f'count({rt})'
    rt_one = lambda r: f'max(jammy_router_probe_success{{router="{r}"}}) or vector(0)'
    gw2 = 'count(jammy_gw_router2_active == 1) or vector(0)'
    bn = f'sum by (node) (rate({ing("jammy-a")}[3m])) * 60'
    bl_hi = f'max({bn})'
    bl_lo = f'(min({bn}) and on () (count({bn}) == 2)) or (0 * max({bn}))'
    bl_n = lambda n: f'round(sum(rate({ing("jammy-a")[:-1]},node="{n}"}}[3m])) * 60 or (0 * {bl_hi}))'
    bl_x, bl_y = bl_n("app-a1"), bl_n("app-a2")
    ya = 3
    yb = 6
    panels.append(label("**A**\n운영", ya))
    ttf = allsite(INFRA_TILE_EXPR["가장 빨리 차는 저장소"])
    assert ttf.startswith("bottomk(1, ") and ttf.endswith(")")
    TT = ttf
    for rx, rep in (
        ("([AB]) 모니터링 데이터 [(]([^)]*)[)]", "$1 $2"),
        ("Garage 객체 저장소 [(]s3-main[)]", "A Garage"),
        ("([AB]) JetStream 전체 저장소", "$1 JetStream"),
        ("([AB]) 스트림 (.*)", "$1 $2"),
    ):
        TT = f'label_replace({TT}, "item", "{rep}", "item", "{rx}")'
    days_item = 'round(clamp_max(tt / 86400, 365))'
    days = 'round(clamp_max(max(tt) / 86400, 365))'
    sel_st = a_sel(["store"], "")
    c_, w_ = f'(count({sel_st},severity="critical"}}) or vector(0))', f'(count({sel_st},severity!="critical"}}) or vector(0))'
    cap = f'scalar(365 - 351.1 * clamp_max((({c_}) + ({w_})) > bool 0, 1) - 11 * (({c_}) > bool 0))'
    upa, tota = 'sum(up{site="jammy-a"})', 'count(up{site="jammy-a"})'
    store_chip = chip(
        5, ya, "저장소",
        "Site A·B 저장소(vm-data·JetStream·디스크·Garage) 중 지금 추세로 가장 먼저 가득 찰 곳과 남은 일수(예: A vm-data 6일). "
        "14일 미만 노랑, 3일 미만 빨강, 가득 차지 않는 추세면 '증가 없음'. "
        "vm-data PVC는 local-path 특성상 노드 전체 디스크 용량을 기준으로 보고한다. 누르면 아래 '저장소 용량 · 가득 참까지' 표로 간다.",
        f'clamp_max({days_item}, {cap})', [("d", days)], "${2} ${1}일", FLEET_UID, ["store"], "", keep=("item",), fold=True,
        thresholds=th(GREY, (0, CRIT), (3, WARN), (14, GREEN_C)), fixups=[("365~(.*)~~~", "증가 없음")])
    store_chip["targets"][0]["expr"] = f'WITH (tt = {TT}) {store_chip["targets"][0]["expr"]}'
    panels += [
        chip(0, ya, "수신", "Site A ingest가 지금 받는 배치 수(분당)와 5xx 응답 비율. 5xx 1% 노랑·5% 빨강, 받는 배치가 없으면 '유휴'(오류 아님). 누르면 Service Health.",
             f'clamp_max({lvl(err("jammy-a"), 0.01, 0.05)}, 2) + ({rate("jammy-a")}) * 0', [("r", f"round({rate('jammy-a')})")], "${1}/분", SV_UID, ["in"], SA,
             fixups=[("0~~~", "유휴")]),
        chip(1, ya, "처리·보관", "왼쪽 = Site A processor의 처리 지연(최근 1분 최대, 수신 후 DB 반영까지), 오른쪽 = archiver 대기열이 비는 데 걸리는 시간(대기 ÷ 처리 속도, S3 보관). 둘 다 42초 노랑·60초 빨강(alert ProcessorLagHigh, Service Health '적체 해소' 기준), 더 나쁜 쪽 색. 누르면 Service Health.",
             f'clamp_min({lvl(lag("jammy-a"), 42, 60)}, scalar({lvl(drain_a, 42, 60)})) + (({lvl(lag("jammy-a"), 42, 60)}) + ({lvl(drain_a, 42, 60)})) * 0',
             [("l", f"round({lag('jammy-a')})"), ("d", f"round({drain_a})")], "${1}초 · ${2}초", SV_UID, ["proc", "arch"], SA),
        chip(2, ya, "신선도", "마지막 portal 분 집계 발행 후 경과(초). 180초 노랑·600초 빨강, 지표가 300초 넘게 멈추면 회색. 누르면 Service Health.",
             f'{lvl(fresh_g, 180, 600)} + ({fresh_g}) * 0', [("f", f"round({fresh_g})")], "신선 ${1}초", SV_UID, ["fresh"], SA),
        chip(3, ya, "NATS", "Site A NATS 서버 정상 수 / 수집 중인 수. 하나라도 빠지면 빨강. 누르면 Infra Health.",
             f'(({nats("jammy-a", True)}) < bool ({nats("jammy-a", False)})) * 2', [("m", nats("jammy-a", True)), ("n", nats("jammy-a", False))],
             "${1}/${2}", INFRA_UID, ["nats"], SA),
        chip(4, ya, "DB", "primary 가동과 동기 standby(db-a1·db-a2) 스트리밍 수 / 2. primary가 없거나 동기 standby가 빠지면 빨강. 누르면 DR·HA.",
             f'(({prim}) < bool 1) * 2 + (({sync}) < bool 2) * 2', [("p", prim), ("s", sync)], "동기 ${2}/2", DR_UID, ["db"], SA,
             fixups=[("0~(.*)~~~", "primary 없음")]),
        store_chip,
        chip(6, ya, "k8s", "Site A k3s 노드 Ready 수 / 전체, 미준비 Deployment가 있으면 노랑. 노드가 빠지면 빨강. 누르면 Workload Detail.",
             f'(({nodes("jammy-a", True)}) < bool ({nodes("jammy-a", False)})) * 2 + (({unav("jammy-a")}) > bool 0)',
             [("m", nodes("jammy-a", True)), ("n", nodes("jammy-a", False))], "${1}/${2}", DETAIL_UID, ["k8s"], SA),
        chip(7, ya, "수집", "Site A 수집 대상(up) 정상 수 / 전체. 99% 미만 노랑, 95% 미만 빨강. 누르면 Service Health.",
             f'((({upa}) / ({tota})) < bool 0.99) + ((({upa}) / ({tota})) < bool 0.95)', [("m", upa), ("n", tota)], "${1}/${2}", SV_UID, ["targets"], SA),
        chip(8, ya, "공유기", "Site A 공유기 jammy-r1·jammy-r2 probe 응답 수 / 전체와 gateway의 router2 전환(jammy_gw_router2_active). 둘 다 응답하고 전환 없음 = 초록 '2/2 응답', 한 대가 꺼졌거나 gateway가 router2로 전환 중 = 노랑 'r1 꺼짐 · 전환 중', 둘 다 꺼짐 = 빨강. probe는 vantage(jammy-a1, 나중에 a2) 중 하나라도 응답하면 확인된 것으로 본다. 누르면 DR·HA.",
             f'clamp_max(clamp_max((({rt_m}) < bool ({rt_n})) + (({gw2}) > bool 0), 1) + (({rt_m}) < bool 1) * 2, 2)',
             [("m", rt_m), ("n", rt_n), ("g", gw2), ("a", rt_one("jammy-r1")), ("b", rt_one("jammy-r2"))], "${1}/${2} 응답", DR_UID, ["router"], SA, fixups=[
                 ("(.*)~(.*)~(.*)~0~0~.*", "r1·r2 꺼짐"),
                 ("(.*)~(.*)~([1-9].*)~0~1~.*", "r1 꺼짐 · 전환 중"), ("(.*)~(.*)~0~0~1~.*", "r1 꺼짐"),
                 ("(.*)~(.*)~([1-9].*)~1~0~.*", "r2 꺼짐 · 전환 중"), ("(.*)~(.*)~0~1~0~.*", "r2 꺼짐"),
                 ("(.*)~(.*)~([1-9].*)~1~1~.*", "2/2 · 전환 중")]),
        chip(9, ya, "균형", "Site A ingest 두 노드(app-a1·app-a2)가 최근 3분간 받은 202 배치/분. 글자 = 'a1 : a2'. 적게 받는 쪽 ÷ 많이 받는 쪽이 50% 이상 = 초록, 미만 = 노랑, 한 노드가 0인데 다른 쪽은 받는 중 = 빨강 'a1 멈춤', 둘 다 분당 1 미만(부하 없음) = 회색 '유휴'.",
             f'(clamp_max((({bl_lo}) / ({bl_hi}) < bool 0.5) + (({bl_lo}) < bool 0.5) * 2, 2)) and on () (({bl_hi}) >= 1)',
             [("x", bl_x), ("y", bl_y), ("i", f"({bl_hi}) < bool 1")], "${1} : ${2}", SV_UID, ["bal"], SA, fixups=[
                 ("(.*)~(.*)~1~.*", "유휴"), ("0~([1-9][0-9]*)~0~.*", "a1 멈춤"), ("([1-9][0-9]*)~0~0~.*", "a2 멈춤")]),
    ]

    panels.append(label("**B**\nDR", yb))
    src = ('max by (source_name) (last_over_time(jetstream_stream_source_lag{site="jammy-b",is_stream_leader="true",'
           'source_name=~"control-jammy-a|evt-(instruction|sequence|status)"}[2m]))')
    mir = f'max({src}) and on () (count({src}) == 4)'
    pm = 'count(probe_success{job="blackbox_path",site=~"jammy-b[12]"} == 1) or vector(0)'
    pn = 'count(probe_success{job="blackbox_path",site=~"jammy-b[12]"})'
    pf = ('(count(jammy_wg2_tailscale_active{job="node",site=~"jammy-b[12]"} == 1) or vector(0)) '
          '+ (count(jammy_gw_router2_active{job="node",site=~"jammy-b[12]"} == 1) or vector(0))')
    bk = allsite(INFRA_TILE_EXPR["백업 경과"])
    upb, totb = 'sum(up{site="jammy-b"})', 'count(up{site="jammy-b"})'
    nb = f'(count({ALL}{SB}}}) or vector(0))'
    panels += [
        chip(0, yb, "수신", "Site B ingest. 평상시 받는 배치가 없는 'DR 대기'는 오류가 아니라 초록이다. failover로 받기 시작하면 분당 배치 수와 5xx 비율(1% 노랑·5% 빨강)을 본다. 누르면 Service Health.",
             f'clamp_max({lvl(err("jammy-b"), 0.01, 0.05)}, 2) + ({rate_b}) * 0', [("r", f"round({rate_b})")], "${1}/분", SV_UID, ["in"], SB,
             fixups=[("0~~~", "DR 대기")]),
        chip(1, yb, "NATS 미러", "Site B JetStream 미러 4개(control-jammy-a, evt-instruction, evt-sequence, evt-status)가 A보다 뒤처진 메시지 수 중 최대. 100건 노랑·1000건 빨강(잠정, alert JetStreamConsumerLagRising 기준). 누르면 DR·HA.",
             lvl(mir, 100, 1000), [("l", f"round({mir})")], "미반영 ${1}", DR_UID, ["nats"], SB),
        chip(2, yb, "DB 복제", "Site B 비동기 replica(db-b2) 스트리밍 여부. 끊기면 노랑, 복제 슬롯 비활성 같은 DB 알람이 울려도 노랑이고 글자가 원인으로 바뀐다. 누르면 DR·HA.",
             f'(({asyn}) < bool 1)', [("a", asyn)], "${1}", DR_UID, ["db"], SB, fixups=[("1~~~", "OK"), ("0~~~", "끊김")]),
        chip(3, yb, "경로·VPN", "Site B 호스트(b1·b2)로 가는 경로 probe 성공 수 / 전체, 우회(wg2 → tailscale, router2) 중이면 '우회'. probe 실패는 빨강, 우회는 노랑. 누르면 DR·HA.",
             f'(({pm}) < bool ({pn})) * 2 + (({pf}) > bool 0)', [("m", pm), ("n", pn), ("f", pf)], "${1}/${2}", DR_UID, ["net"], SB,
             fixups=[("(.*)~(.*)~[1-9].*~~~", "${1}/${2} 우회")]),
        chip(4, yb, "k8s", "Site B k3s 노드 Ready 수 / 전체, 미준비 Deployment가 있으면 노랑(DR 대기 중 replica 0인 것은 제외). 노드가 빠지면 빨강. 누르면 Workload Detail.",
             f'(({nodes("jammy-b", True)}) < bool ({nodes("jammy-b", False)})) * 2 + (({unav("jammy-b")}) > bool 0)',
             [("m", nodes("jammy-b", True)), ("n", nodes("jammy-b", False))], "${1}/${2}", DETAIL_UID, ["k8s"], SB),
        chip(5, yb, "백업", "마지막 성공 백업 이후 경과 시간(pgBackRest). 25시간 초과 노랑·26시간 초과 빨강(Infra Health 기준), 지표가 600초 넘게 멈추면 회색. 누르면 Infra Health.",
             lvl(bk, 25, 26), [("h", f"round(({bk}) * 10) / 10")], "${1}h", INFRA_UID, ["backup"], ""),
        chip(6, yb, "수집", "Site B 수집 대상(up) 정상 수 / 전체. 99% 미만 노랑, 95% 미만 빨강. 누르면 Service Health.",
             f'((({upb}) / ({totb})) < bool 0.99) + ((({upb}) / ({totb})) < bool 0.95)', [("m", upb), ("n", totb)], "${1}/${2}", SV_UID, ["targets"], SB),
        comp_chip((xb[7][0], yb, xb[7][1], 3)),
        chip(8, yb, "알람", "Site B에 울리는 알람 수(어느 부분이든). 없으면 초록, warning 노랑, critical 빨강. 누르면 아래 알람 표로 간다.",
             "vector(0)", [("n", nb)], "${1}건", FLEET_UID, ["db", "nats", "net", "k8s", "store", "backup", "in", "bal", "router", "proc", "arch", "fresh", "targets"], SB),
    ]

    # ---- row 4: per-node flow charts (a node that stops must show as a line at 0)
    y = 9
    ch = 8
    y2 = y + ch
    h5 = 7
    NC = {"app-a1": "#5794F2", "app-a2": "#FF9830", "app-b2": "#B877D9", "app-main": "#73BF69"}
    node_ov = [ov(n, [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}], "byName") for n, c in NC.items()]
    ing_n = f'sum by (node) (rate({http_}_count{{service="ingest",http_route="/v1/batches",http_request_method="POST",http_response_status_code="202"}}[{RI}])) * 60'
    prc_n = f'sum by (node) (rate(jammy_processor_batches_total{{result=~"ok|duplicate"}}[{RI}])) * 60'
    arc_n = f'sum by (node) (rate(jammy_archiver_messages_total[{RI}])) * 60'
    NOTE = " 노드마다 선 하나(합계 선 없음), 같은 노드는 세 차트에서 같은 색. 한 노드가 멈추면 그 선이 0으로 떨어진다. 누르면 Service Health."
    flows = [ts(t, d + NOTE, (x, y, 8, ch), [tgt(e, "{{node}}")], "suffix:/min", overrides=node_ov) for t, d, e, x in (
        ("수신 (배치/분, 노드별)", "노드별 ingest가 수락(HTTP 202)한 배치 수(Service Health ①과 같은 식).", ing_n, 0),
        ("처리 (배치/분, 노드별)", "노드별 processor가 처리한 배치 수(정상+중복).", prc_n, 8),
        ("보관 (배치/분, 노드별)", "노드별 archiver가 보관한 메시지 수.", arc_n, 16))]
    lead = lambda m: (f'sum by (consumer_name) (max by (site, stream_name, consumer_name) '
                      f'(avg_over_time({m}{{job="nats",consumer_name=~"processor|archiver",site=~"{SITE_ALL_RE}"}}[5m])))')
    bl = (f'label_replace(label_replace({lead("jetstream_consumer_num_pending")} + {lead("jetstream_consumer_num_ack_pending")}, '
          f'"b", "processor 대기열", "consumer_name", "processor"), "b", "archiver 대기열", "consumer_name", "archiver")')
    backlog = ts("처리 적체 (건)",
                 "processor(DB 반영 대기)와 archiver(S3 보관 대기) consumer의 대기 + 처리 중 메시지 수(Infra Health '메시지 적체'와 같은 식). 0 근처가 정상이고 계속 늘면 처리가 못 따라간다. 점선: 100건 주의(잠정), 1000건 위험(alert JetStreamConsumerLagRising). 누르면 Service Health.",
                 (0, y2, 5, h5), [tgt(bl, "{{b}}")], "short")
    lines(backlog, 100, 1000, softmax=False)
    lat = lambda q, b: f'histogram_quantile({q}, sum by (le) (rate({b}[{RI}])))'
    latency = ts("단계별 지연 p95·p99 (초)",
                 "단계별 처리 시간: ingest 배치 응답 p95(5xx 제외), processor DB 커밋 p99, archiver S3 업로드 p99. 오르면 그 단계가 병목이다. 경보선(응답 p95 0.35·0.5초)은 평소 값에 비해 멀어 축을 누르므로 그리지 않았다. 누르면 Service Health.",
                 (5, y2, 5, h5), [tgt(lat(0.95, f'{http_}_bucket{{service="ingest",http_route="/v1/batches",http_response_status_code!~"5.."}}'), "ingest 응답 p95"),
                                  tgt(lat(0.99, "jammy_processor_commit_duration_seconds_bucket"), "processor DB 커밋 p99"),
                                  tgt(lat(0.99, "jammy_archiver_upload_duration_seconds_bucket"), "archiver 업로드 p99")], "s")
    for p in flows + [backlog, latency]:
        p["options"]["legend"] = {"displayMode": "list", "placement": "bottom", "showLegend": True}
    for p, uid in [(f, SV_UID) for f in flows] + [(backlog, SV_UID), (latency, SV_UID)]:
        p["fieldConfig"]["defaults"]["links"] = [uid_link("상세 대시보드 열기", uid)]
        p["links"] = [uid_link("상세 대시보드 열기", uid)]
    panels += flows + [backlog, latency]

    # ---- firing alerts
    e_src = '(time() - ALERTS_FOR_STATE{alertname!="Watchdog"}) and ignoring (alertstate) ALERTS{alertstate="firing"}'
    e = e_src
    for lbl, rx in (("instance", "(.*)"), ("job", "(.*)"), ("node", "(.+)"), ("db_node", "(.+)"), ("stream_name", "(.+)"), ("pod", "(.+)")):
        e = f'label_replace({e}, "tgt", "$1", "{lbl}", "{rx}")'
    e = site(site(e, "jammy-a", "jammy-b"), "jammy-(main|a1|a2)", "jammy-b[12]")
    e = f'label_replace({e}, "s", "관측", "site", "jammy-obs")'
    e = f'label_replace({e}, "d", "{INFRA_UID}", "", "")'
    for rx, uid in (("(Ingest|Processor|Archiver|Portal|Dispatcher|Instruction|AppMetrics|HighHttp).*", SV_UID),
                    ("(Pod|Node|K8s|K3s|Scheduler|Control|Etcd|Cluster|Kube).*", DETAIL_UID),
                    ("(Postgres|Replica|Replication|PgBackRest|Multiple|Failover|Wg2|Gw|Router|Site|PathProbe|Bond).*", DR_UID)):
        e = f'label_replace({e}, "d", "{uid}", "alertname", "{rx}")'
    none = ('label_replace(label_replace(label_replace(vector(-1), "alertname", "울리는 알람 없음", "", ""), "severity", "ok", "", ""), "d", "%s", "", "") '
            'unless on () ALERTS{alertstate="firing",alertname!="Watchdog"}' % FLEET_UID)
    sev_map = [{"type": "value", "options": {"critical": {"text": "위험", "color": CRIT, "index": 0}, "warning": {"text": "주의", "color": WARN, "index": 1},
                                             "ok": {"text": "정상", "color": "transparent", "index": 2}}},
               {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "transparent", "index": 9}}}]
    alerts = base("table", "지금 울리는 알람",
                  "지금 firing 중인 알람(vmalert ALERTS, Watchdog 제외). 위험(critical) 먼저, 알람 이름을 누르면 관련 대시보드로 간다(이름 앞부분으로 고름: Ingest·Processor·Archiver·Portal 등 → Service Health, Pod·Node·K8s 등 → Workload Detail, Postgres·Replica·Router·Site 등 → DR·HA, 그 밖 → Infra Health). "
                  "경과 = 알람이 켜진 뒤 시간. 대상 = pod·node·db_node 등 알람 라벨. 알람이 없으면 '울리는 알람 없음' 한 줄만 보인다.",
                  (10, y2, 6, h5), [tgt(f'{e} or {none}', "", table=True)], "s", [], thresholds=th("transparent"), mappings=[
                      {"type": "value", "options": {"-1": {"text": "-", "color": "transparent", "index": 0}}}])
    ad = alerts["fieldConfig"]["defaults"]
    ad["custom"] = {"align": "left", "cellOptions": {"type": "auto"}, "inspect": False}
    alerts["fieldConfig"]["overrides"] = [
        ov("severity", [{"id": "displayName", "value": "심각도"}, {"id": "mappings", "value": sev_map}, {"id": "custom.width", "value": 70},
                        {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}}], "byName"),
        ov("alertname", [{"id": "displayName", "value": "알람"},
                         {"id": "links", "value": [uid_link("관련 대시보드 열기", "${__data.fields.d}")]}], "byName"),
        ov("s", [{"id": "displayName", "value": "사이트"}, {"id": "custom.width", "value": 70}], "byName"),
        ov("tgt", [{"id": "displayName", "value": "대상"}], "byName"),
        ov("Value", [{"id": "displayName", "value": "경과"}, {"id": "custom.width", "value": 90}, {"id": "decimals", "value": 1}], "byName"),
        ov("d", [{"id": "custom.hidden", "value": True}], "byName"),
    ]
    order = ["severity", "alertname", "s", "tgt", "Value", "d"]
    alerts["transformations"] = [
        {"id": "filterFieldsByName", "options": {"include": {"names": order}}},
        {"id": "organize", "options": {"indexByName": {n: i for i, n in enumerate(order)}}},
    ]
    alerts["options"] = {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}, "sortBy": [{"displayName": "심각도", "desc": False}]}
    panels.append(alerts)
    banner["fieldConfig"]["defaults"]["links"] = [uid_link("지금 울리는 알람", FLEET_UID, f"&viewPanel=panel-{alerts['id']}")]

    storage_all = copy.deepcopy(MOVED_STORAGE[0])
    storage_all["id"] = next(_ids)
    storage_all["gridPos"] = {"x": 16, "y": y2, "w": 8, "h": h5}
    panels.append(storage_all)
    store_chip["fieldConfig"]["defaults"]["links"] = [uid_link("저장소 용량 · 가득 참까지", FLEET_UID, f"&viewPanel=panel-{storage_all['id']}")]

    return panels


# =================================================================== write
def write(rel, panels, meta=None, variables=None, links=None):
    p = ROOT / rel
    d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if meta:
        d.update(meta)
    d["panels"] = panels
    d["templating"] = {"list": variables or []}
    if links is not None:
        d["links"] = links
    text = json.dumps(d, ensure_ascii=False, indent=2)
    # $site holds a regex such as "jammy-b|jammy-b1|jammy-b2". Plain $site makes the Prometheus datasource escape
    # the pipes, so every series stops matching. ${site:raw} passes the regex unchanged.
    text = text.replace('site=~\\"$site\\"', 'site=~\\"${site:raw}\\"')
    assert '"$site\\"' not in text and '\\"$site\\"' not in text, rel
    p.write_text(text + "\n", encoding="utf-8")
    bottom = max(x["gridPos"]["y"] + x["gridPos"]["h"] for x in panels)
    print(rel, "panels", len(panels), "max(y+h)", bottom)


def new_meta(uid, title, desc, tags, time_from="now-3h"):
    return {"id": None, "uid": uid, "title": title, "description": desc, "tags": tags, "schemaVersion": 41,
            "version": 1, "editable": False, "timezone": "browser", "refresh": "30s", "graphTooltip": 1,
            "liveNow": False, "time": {"from": time_from, "to": "now"}, "annotations": {"list": []}}


def dash_link(title, uid):
    return {"title": title, "type": "link", "url": f"/d/{uid}/?${{__url_time_range}}&${{site:queryparam}}",
            "targetBlank": False, "icon": "dashboard", "tooltip": "", "asDropdown": False, "includeVars": False,
            "keepTime": False, "tags": []}


if __name__ == "__main__":
    # Same nav order on every dashboard; a dashboard does not link to itself.
    nav_all = [("Fleet Overview", FLEET_UID), ("Fleet Components", COMP_UID), ("Fleet DR·HA", DR_UID),
               ("Service Health", SV_UID), ("Infra Health", INFRA_UID), ("K8s Workload Detail", DETAIL_UID)]
    nav_for = lambda uid: [dash_link(t, u) for t, u in nav_all if u != uid]
    nav = nav_for(None)
    health = service_health()
    # Site B apps are replicas 0 in normal operation: say so instead of a bare "No data".
    app_only = ("Ingest 수락", "서버 오류율", "응답 p95", "ingest 5xx 비율", "ingest 응답 p95", "HTTP 요청", "파이프라인", "①", "②", "③", "④",
                "응답 지연", "Processor 처리", "적체 해소", "유입/처리", "서버 오류율")
    for p in health:
        if p["title"].startswith(app_only):
            # KPI tiles are narrow: short text there.
            p["fieldConfig"]["defaults"]["noValue"] = "- (B=DR 대기)" if p["type"] == "stat" else "데이터 없음 (Site B = DR 대기)"
    write("01. Overview/service-health.json", health, meta={"title": "01-4. Service Health (서비스 상태)"}, variables=[site_var()], links=nav_for(SV_UID))
    infra = infra_optimal()
    for panel in infra:
        for target in panel["targets"]:
            target["expr"] = target["expr"].replace("$site", SITE_ALL_RE)
    write("01. Overview/infra-optimal.json", infra,
          meta={"title": "01-5. Infra Health (인프라 상태)",
                "description": "Site A·B 인프라 서비스 상태(NATS·Garage·DB·AWS), 호스트 CPU·메모리·디스크, 네트워크, JetStream 적체, 백업·WAL·복제 지연을 한 화면에서 본다. 저장소 용량·가득 참까지 표는 Fleet Overview로 옮겼다."},
          links=nav_for(INFRA_UID))
    dr = dr_ha()
    write("01. Overview/dr-ha.json", dr,
          meta=new_meta("jammy-dr-ha", "01-3. Fleet DR·HA (재해복구 상태)",
                        "A가 죽으면 B가 넘겨받을 수 있는 상태인가 / 지금 A·B 중 누가 주인인가 / 장비 한 대·공유기 한 대가 빠져도 예비가 남았나를 한 화면에서 본다.",
                        ["jammy", "overview", "dr", "ha"]),
          variables=[dict(site_var(), hide=2)], links=nav_for(DR_UID))
    write("03. By Server & Service/workload-detail.json", workload_detail(),
          meta=new_meta(DETAIL_UID, "03-4. K8s 워크로드 현황",
                        "맨 위는 k8s 전체 현황(노드·Deployment·Pod·재시작·OOM·API server). 아래는 노드·서비스·Pod 단위 상세: Pod 표, Pod별 CPU·메모리·throttling, 앱 지표. 오버뷰 칸을 누르면 여기로 온다.",
                        ["jammy", "detail", "workload"]),
          variables=[site_var(), query_var("node", "노드", 'label_values(kube_node_info{node=~"app-.*",site=~"$site"}, node)'),
                     query_var("service", "서비스", f'label_values(kube_pod_container_info{{{WD_NS},site=~"$site",container!="migrate"}}, container)'),
                     query_var("pod", "Pod", f'label_values(kube_pod_info{{{WD_NS},site=~"$site",node=~"$node"}}, pod)', hide=2)],
          links=nav_for(DETAIL_UID))
    write("01. Overview/fleet-overview.json", fleet_overview(),
          meta=new_meta(FLEET_UID, "01-1. Fleet Overview (전체 현황)",
                        "한눈에 보는 전체 상태: 정상인지, 아니면 어디가 문제인지. 아래에 흐름 차트, 지금 울리는 알람, 저장소 용량·가득 참까지 표가 있다. 칸을 누르면 해당 상세 대시보드로 간다.",
                        ["jammy", "overview", "sre"], time_from="now-1h"),
          links=nav_for(FLEET_UID))
    write("01. Overview/fleet-components.json", fleet_components(),
          meta=new_meta(COMP_UID, "01-2. Fleet Components (구성요소 생존)",
                        "구성요소(앱 서비스·NATS·DB·서버·VM·k3s·관측 서버·수집기)마다 칸 하나로 살아있는지 본다. 초록 = 살아있음, 빨강 = 죽음(up 0 · 기대한 pod 수보다 적음 · DB/NATS 자체 점검 실패), "
                        "회색 = 데이터 없음(조회 결과가 없으면 절대 초록이 아니다). 앱 서비스 칸의 숫자 = 살아있는 pod / 있어야 할 pod, replica 0인 Site B 'DR 대기'는 회색이고 죽은 것으로 세지 않는다. Fleet Overview의 '구성요소' 칸이 이 보드의 요약이다.",
                        ["jammy", "overview", "sre"], time_from="now-1h"),
          links=nav_for(COMP_UID))
