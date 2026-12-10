#!/usr/bin/env python3
"""Generate the overview, detail and DR/HA Grafana dashboards (redesign 2026-12-10).

Usage: python3 tools/gen_dashboards.py [repo_root]

Writes:
  hub/grafana/dashboards/01. Overview/service-health.json        (uid jammy-service-health)
  hub/grafana/dashboards/04. Infrastructure/infra-optimal.json   (uid jammy-infra-optimal)
  hub/grafana/dashboards/03. By Server & Service/workload-detail.json (uid jammy-workload-detail)
  hub/grafana/dashboards/01. Overview/dr-ha.json                  (uid jammy-dr-ha)

Principles (design doc §3, §10-§13): overview = "is anything wrong, and where", detail = "what exactly";
color means state only; healthy is quiet; missing data is grey, never a green 0.
"""
import copy
import json
import sys
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]) / "hub/grafana/dashboards"
DS = {"type": "prometheus", "uid": "prometheus"}

# Site families (P7): Site A blue, Site B purple; nodes are shades of their site family.
A_BLUE, B_PURPLE = "#3274D9", "#A352CC"
NODE_COLOR = {"app-main": "#1F60C4", "app-a1": "#3274D9", "app-a2": "#8AB8FF",
              "app-b1": "#A352CC", "app-b2": "#CA95E5"}
HOST_COLOR = {"jammy-main": "#1F60C4", "jammy-a1": "#3274D9", "jammy-a2": "#8AB8FF",
              "jammy-b1": "#A352CC", "jammy-b2": "#CA95E5"}
SVC_COLOR = {"ingest": "#3274D9", "processor": "#12A5A5", "archiver": "#6E77E8", "dispatcher": "#8AB8FF",
             "instruction-api": "#5794F2", "portal-publisher": "#73BFB8", "portal-web": "#1F60C4",
             "operator-dashboard": "#B0B0B0"}
OK_BG, WARN, CRIT, STANDBY, GREY = "#24452F", "#E0B400", "#C4162A", "#3D5A80", "#4A4A4A"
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


def kpi(title, desc, x, targets, unit, thresholds, decimals=None, no_value=None, mappings=None,
        text_mode="value", w=4, value_size=26, graph="none"):
    """KPI tile: healthy is quiet (colorMode value, no background fill; C1)."""
    if isinstance(targets, str):
        targets = [tgt(targets, title, instant=True)]
    return stat(title, desc, (x, 0, w, 3), targets, unit, thresholds, decimals, color_mode="value", graph=graph,
                text_mode=text_mode, value_size=value_size, title_size=12, no_value=no_value, mappings=mappings)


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
        "-2": {"text": "- 없음", "color": GREY, "index": 2}}},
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


NODE_OV = [color_ov(f"/{n}/", c) for n, c in NODE_COLOR.items()]
SHORT_SVC = {"instruction-api": "instr-api", "operator-dashboard": "op-dash", "portal-publisher": "publisher"}
SVC_OV = [color_ov(f"/^{SHORT_SVC.get(n, n)}$/", c) for n, c in SVC_COLOR.items()]


def short_svc(e):
    for full, short in SHORT_SVC.items():
        e = f'label_replace({e}, "container", "{short}", "container", "{full}")'
    return e


def nsite(e):
    """Label s = A / B from the k8s node name (app-main, app-a1 -> A; app-b1 -> B)."""
    return f'label_replace(label_replace({e}, "s", "A", "node", "app-(main|a[12])"), "s", "B", "node", "app-b[12]")'


NODE_NAMES = [{"type": "value", "options": {n: {"text": f"{'B' if '-b' in n else 'A'} · {n}", "index": i}
                                            for i, n in enumerate(["app-main", "app-a1", "app-a2", "app-b1", "app-b2"])}}]
DB_NAMES = [{"type": "value", "options": {n: {"text": f"{'B' if n.endswith('b2') else 'A'} · {n}", "index": i}
                                          for i, n in enumerate(["db-main", "db-a1", "db-a2", "db-b2"])}}]
JS = 'namespace="jammy"'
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


# =================================================================== Service Health
def service_health():
    global _ids
    _ids = iter(range(1, 200))
    http = "http_server_request_duration_seconds"
    sel = 'job="jammy",site=~"$site"'
    up_a, up_b = 'up{site="jammy-a"}', 'up{site="jammy-b"}'
    panels = [
        kpi("가용성 A · B", "사이트별 수집 대상 중 up=1 비율. 99% 이상 정상, 95% 미만 장애(빨강). 사이트 수집이 끊기면 그 사이트 값이 No data(회색)로 보인다(0이나 100%로 보이지 않음). $site 필터와 무관하게 두 사이트를 모두 표시.", 0,
            [tgt(f"sum({up_a}) / count({up_a})", "Site A", instant=True),
             tgt(f"sum({up_b}) / count({up_b})", "Site B", instant=True)],
            "percentunit", TH_HIGH(0.95, 0.99), 1, no_value="수집 없음", text_mode="value_and_name", value_size=20),
        kpi("Ingest 수락", "분당 수락된 ingest 이벤트 수. 부하 발생기가 동작 중이면 수십~수백/min(초록). 1/min 미만은 유휴(회색)이며 장애가 아니다. 수집 중단이면 No data.", 4,
            f'sum(rate(jammy_ingest_events_total{{result="accepted",site=~"$site"}}[{RI}])) * 60', "suffix:/min",
            th(GREY, (1, "green")), 0, no_value="No data"),
        kpi("서버 오류율", "HTTP 5xx 응답 비율(전 서비스). 1% 미만 정상, 5% 이상 장애. 4xx(클라이언트 오류)는 포함하지 않는다. 5xx 시리즈가 아직 없으면 트래픽이 있을 때만 0으로 계산한다.", 8,
            f'(sum(rate({http}_count{{{sel},http_response_status_code=~"5.."}}[{RI}])) or sum(rate({http}_count{{{sel}}}[{RI}])) * 0) / sum(rate({http}_count{{{sel}}}[{RI}]))',
            "percentunit", TH_LOW(0.01, 0.05), 2, mappings=NODATA_GREY),
        kpi("응답 p95 (성공)", "성공 요청(5xx 제외) HTTP 응답 시간 95 백분위. 0.5초 미만 정상, 1초 이상 느림.", 12,
            f'histogram_quantile(0.95, sum by (le) (rate({http}_bucket{{{sel},http_route!="unmatched",http_response_status_code!~"5.."}}[{RI}])))',
            "s", TH_LOW(0.5, 1), mappings=NODATA_GREY),
        kpi("데이터 신선도", "마지막 portal 분 집계 발행 이후 경과. 3분 미만 정상, 10분 이상 정체. instant 조회이며 지표가 5분 넘게 갱신되지 않으면 '수집 중단'(회색)으로 표시한다(마지막 값 유지 안 함).", 16,
            'time() - max(jammy_portal_publish_last_minute_seconds) and on () (time() - max(timestamp(jammy_portal_publish_last_minute_seconds)) < 300)',
            "s", TH_LOW(180, 600), 0, no_value="수집 중단"),
        kpi("명령 실패 (1h)", "최근 1시간 plant 명령 실패(acked 외)와 dispatcher SQS 오류 건수. 0 정상. 두 카운터가 모두 없으면 No data(회색). 카운터가 있으면 실패 결과 시리즈가 없을 때만 0.", 20,
            'sum(label_replace(sum(increase(jammy_plantsim_commands_total{result!="acked"}[1h])) or sum(increase(jammy_plantsim_commands_total[1h])) * 0, "k", "plant", "", "") '
            'or label_replace(sum(increase(jammy_dispatcher_sqs_total{result="error"}[1h])) or sum(increase(jammy_dispatcher_sqs_total[1h])) * 0, "k", "sqs", "", ""))',
            "none", th("green", (1, "red")), 0),
    ]

    # Service status matrix (P3): rows = node (where), columns = service (what), cell = ready replicas.
    # Fallbacks when no ready pod series exists for a cell (mode-aware, see DR_STANDBY / B_ACTIVE).
    svcs = [("ingest", "ingest"), ("processor", "processor"), ("archiver", "archiver"), ("portal-publisher", "publisher"),
            ("portal-web", "portal-web"), ("instruction-api", "instr-api"), ("dispatcher", "dispatcher"),
            ("operator-dashboard", "op-dash")]
    tg = []
    for c, _ in svcs:
        dep = f'kube_deployment_spec_replicas{{{JS},site="jammy-b",deployment="jammy-platform-{c}"}}'
        # Site B row. Normal mode: DR_STANDBY services show "DR 대기"; others show it only at replicas 0.
        # Failover mode: every service is expected on Site B, so a missing one is 0 (red).
        # Gate: Site B is selected in $site and its targets are scraped.
        b_val = "vector(-1)" if c in DR_STANDBY else f"max({dep} == 0) * 0 - 1"
        b_state = (f'label_replace({by_mode(b_val, "vector(0)")}, "node", "app-b2", "", "") '
                   f'and on () count(up{{site=~"$site",site="jammy-b"}}) > 0')
        # Site A rows in failover mode: nodes that ran this service in the last day show 0 (stopped) instead of "-".
        a_stop = (f'(count by (node) (last_over_time(kube_pod_info{{{JS},site=~"$site",site!="jammy-b",created_by_name=~"jammy-platform-{c}-.*"}}[1d])) * 0) '
                  f'and on () {B_ACTIVE}')
        tg.append(tgt(f'sum by (node) (kube_pod_container_status_ready{{{JS},site=~"$site",container="{c}"}} '
                      f'* on (site, pod) group_left (node) kube_pod_info{{{JS}}}) or {b_state} or {a_stop}'))
    names = [n for _, n in svcs]
    links = [ov(f"Value #{chr(65 + i)}", [{"id": "links", "value": [detail_link(f"${{__data.fields.node}} · {c} 상세", "${__data.fields.node}", c)]}], "byName")
             for i, (c, _) in enumerate(svcs)]
    m = table("서비스 상태 (노드 × 서비스)",
              "행 = 노드(app-main·app-a1·app-a2 = Site A, app-b2 = Site B), 열 = 서비스(publisher = portal-publisher, instr-api = instruction-api, op-dash = operator-dashboard). 칸 = 그 노드에서 ready인 replica 수. ✓ 차분한 초록 정상, ✗ 빨강 = Pod가 있으나 ready 0, '-' = 배치 없음. 평상시(Site A 활성) Site B 행: ◇ DR 대기 = 지금 꺼져 있고 failover 때 기동(ingest·processor·archiver·publisher·portal-web·dispatcher). failover(Site B가 lease 보유 또는 B dispatcher replicas > 0) 때는 Site B에 모든 서비스가 있어야 해서 빠진 칸이 ✗, Site A 행은 ✗(중단)로 바뀐다. app-b1에는 jammy pod가 없고, b1/b2의 jammy 밖 워크로드는 보지 않는다. 칸을 누르면 Workload Detail로 이동.",
              (0, 3, 9, 8), tg, "node", dict(zip("ABCDEFGH", names)), mappings=READY_MAP,
              overrides=[ov("node", [{"id": "displayName", "value": "노드"}], "byName")] + links,
              key_width=105, widths={f"Value #{chr(65 + i)}": 72 for i in range(len(svcs))})
    panels.append(m)

    site_node = [*NODE_OV, color_ov("/^Site B/", B_PURPLE)]
    # Key numbers as bars (user ruling 12-10): one bar per site·service, value text, threshold color.
    # Trends per node stay in Workload Detail (HTTP 요청, p95) and the pipeline row below.
    req_svc = f'sum by (site, service) (rate({http}_count{{{sel}}}[{RI}])) * 60'
    p95_svc = (f'histogram_quantile(0.95, sum by (site, service, le) (rate({http}_bucket{{{sel},http_route!="unmatched",'
               f'http_response_status_code!~"5.."}}[{RI}])))')

    def per(metric, result, label):
        return site(f'label_replace(sum by (site) (rate({metric}{{result=~"{result}",site=~"$site"}}[{RI}])) * 60, "service", "{label}", "", "")')
    panels.append(bars(
        "처리량 (/min, 사이트·서비스별)",
        "지금 분당 처리량. HTTP 요청(서비스별)과 파이프라인 단계(① ingest 수락, ② processor 배치, ③ archiver 업로드, ④ portal 발행). 막대는 서로 비교용이며 색은 의미 없음(파랑). 평소 수준이면 정상. Site B는 HTTP 지표를 노출하지 않아 막대가 없다. 시간 추이는 아래 ①~④와 Workload Detail.",
        (9, 3, 5, 8),
        [tgt(f'sort_desc({site(req_svc)})', "{{s}} · {{service}} 요청"),
         tgt(per("jammy_ingest_events_total", "accepted", "① ingest 수락"), "{{s}} · {{service}}"),
         tgt(per("jammy_processor_batches_total", "ok|duplicate", "② processor 배치"), "{{s}} · {{service}}"),
         tgt(per("jammy_archiver_files_total", "ok", "③ archiver 업로드"), "{{s}} · {{service}}"),
         tgt(per("jammy_portal_publish_total", "ok", "④ portal 발행"), "{{s}} · {{service}}")],
        "suffix:/min", th(A_BLUE), 1))
    panels.append(bars(
        "응답 p95 (성공, 사이트·서비스별)",
        "성공 요청(5xx 제외)의 p95 응답 시간, 사이트·서비스별, 느린 순. 0.5초 미만 초록, 0.5초 이상 노랑, 1초 이상 빨강(막대 끝 = 1초). 실패 요청은 빠르게 끝나 지연을 왜곡하므로 뺐다. 노드별 추이는 Workload Detail.",
        (14, 3, 5, 8),
        [tgt(f'sort_desc({site(p95_svc)})', "{{s}} · {{service}}")],
        "s", th("green", (0.5, "yellow"), (1, "red")), 0, vmax=1))

    def ratio(metric, bad, label):
        tot = f'sum by (site) (rate({metric}{{site=~"$site"}}[{RI}]))'
        return site(f'label_replace((sum by (site) (rate({metric}{{{bad},site=~"$site"}}[{RI}])) or {tot} * 0) / ({tot} > 0), "service", "{label}", "", "")')
    http_all = f'sum by (site, service) (rate({http}_count{{{sel}}}[{RI}]))'
    err_svc = f'(sum by (site, service) (rate({http}_count{{{sel},http_response_status_code=~"5.."}}[{RI}])) or {http_all} * 0) / ({http_all} > 0)'
    panels.append(bars(
        "서버 오류율 (사이트·서비스별)",
        "서버 측 실패 비율, 높은 순. HTTP 서비스는 5xx ÷ 전체 요청, instruction은 내부 오류(result=error), processor는 ok·duplicate가 아닌 배치, archiver는 실패 업로드 비율. 0%(빈 막대) 정상, 1% 이상 노랑, 5% 이상 빨강(막대 끝 = 10%). 클라이언트 오류(404·4xx·ingest 거부)는 장애가 아니라 여기 넣지 않는다: 02-3 Errors & Rejections.",
        (19, 3, 5, 8),
        [tgt(f'sort_desc({site(err_svc)})', "{{s}} · {{service}}"),
         tgt(ratio("jammy_instruction_requests_total", 'result="error"', "instruction 처리"), "{{s}} · {{service}}"),
         tgt(ratio("jammy_processor_batches_total", 'result!~"ok|duplicate"', "processor 배치"), "{{s}} · {{service}}"),
         tgt(ratio("jammy_archiver_files_total", 'result!="ok"', "archiver 업로드"), "{{s}} · {{service}}")],
        "percentunit", th("green", (0.01, "yellow"), (0.05, "red")), 1, vmax=0.1))

    def by_node(e):
        return site(f'sum by (site, node) ({e})')

    panels += [
        ts("① Ingest 수락 (/min)", "노드별 분당 수락 이벤트. 일정한 선이 정상. 거부는 '오류' 패널.", (0, 11, 6, 5),
           [tgt(by_node(f'rate(jammy_ingest_events_total{{result="accepted",site=~"$site"}}[{RI}]) * 60'), "{{s}} · {{node}}")],
           "suffix:/min", site_node),
        ts("② Processor 배치 (/min)", "노드별 분당 처리 배치(정상+중복). 일정한 선이 정상. 처리 실패는 '오류' 패널, 처리 지연은 Workload Detail.", (6, 11, 6, 5),
           [tgt(by_node(f'rate(jammy_processor_batches_total{{result=~"ok|duplicate",site=~"$site"}}[{RI}]) * 60'), "{{s}} · {{node}}")],
           "suffix:/min", site_node),
        ts("③ Archiver 업로드 (/min)", "노드별 분당 S3 업로드 성공 파일 수. 일정한 선이 정상. 실패는 '오류' 패널, Seal 건수는 '제어 흐름'.", (12, 11, 6, 5),
           [tgt(by_node(f'rate(jammy_archiver_files_total{{result="ok",site=~"$site"}}[{RI}]) * 60'), "{{s}} · {{node}}")],
           "suffix:/min", site_node),
        ts("④ Portal 발행 (/min)", "노드별 분당 portal 발행 성공 수. 1분 주기라 약 1/min이 정상.", (18, 11, 6, 5),
           [tgt(by_node(f'rate(jammy_portal_publish_total{{result="ok",site=~"$site"}}[{RI}]) * 60'), "{{s}} · {{node}}")],
           "suffix:/min", site_node),
    ]

    def inc1h(e, name):
        # Counter present but no matching result yet -> 0; counter absent -> No data (P8).
        metric = e.split("{")[0]
        return tgt(f'sum(increase({e}[1h])) or sum(increase({metric}[1h])) * 0 or vector(-1)', name, instant=True)

    panels.append(stat(
        "제어 흐름·산출 (최근 1h)", "최근 1시간 완료 건수: 지시 수락 → SQS 삽입 → 명령 ACK → plant ACK, 그리고 Seal·Portal 발행(약 60이 정상). 지시·명령은 운영자가 보낼 때만 생긴다. 카운터가 없으면 No data.",
        (0, 16, 8, 4),
        [inc1h('jammy_instruction_requests_total{result="accepted"}', "지시 수락"),
         inc1h('jammy_dispatcher_sqs_total{result="inserted"}', "SQS 삽입"),
         inc1h('jammy_dispatcher_commands_total{result="acked"}', "명령 ACK"),
         inc1h('jammy_plantsim_commands_total{result="acked"}', "plant ACK"),
         inc1h('jammy_archiver_seals_total{result="ok"}', "Seal"),
         inc1h('jammy_portal_publish_total{result="ok"}', "Portal 발행")],
        "none", th("text"), 0, color_mode="value", text_mode="value_and_name", value_size=18, title_size=11,
        no_value="No data", mappings=[{"type": "value", "options": {"-1": {"text": "- 미수집", "color": "#808080", "index": 0}}}]))
    panels.append(ts(
        "메시지 적체 (건)", "processor 대기와 archiver 미확인(ack 대기) 메시지, 노드별. 0 근처에서 오르내리면 정상, 계속 쌓이면 소비 지연.",
        (8, 16, 8, 5),
        [tgt(site('sum by (site, node) (jammy_processor_consumer_pending{site=~"$site"})'), "{{s}} · {{node}} · processor"),
         tgt(site('sum by (site, node) (jammy_archiver_unacked_messages{site=~"$site"})'), "{{s}} · {{node}} · archiver")],
        "none", [*site_node, ov("/archiver/", [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [6, 4]}},
                                              {"id": "custom.fillOpacity", "value": 0}])]))

    deps = [("NATS 게시", "jammy_ingest_store_duration_seconds_bucket", 'jammy_dispatcher_control_events_total{result="error"}'),
            ("PG 커밋", "jammy_processor_commit_duration_seconds_bucket", 'jammy_processor_batches_total{result!~"ok|duplicate"}'),
            ("S3 업로드", "jammy_archiver_upload_duration_seconds_bucket", 'jammy_archiver_files_total{result!="ok"}'),
            ("명령 전송", "jammy_dispatcher_dispatch_duration_seconds_bucket", 'jammy_dispatcher_sqs_total{result="error"}'),
            ("Garage API", 'api_s3_request_duration_bucket{job="garage"}', 'api_s3_error_counter{job="garage"}')]

    def dep_name(e, n):
        return f'label_replace({e}, "dep", "{n}", "", "")'

    p95 = " or ".join(dep_name(f'histogram_quantile(0.95, sum by (le) (rate({b}[{RI}])))', n) for n, b, _ in deps)
    errs = " or ".join(dep_name(f'(sum(increase({e}[1h])) or sum(increase({e.split("{")[0]}[1h])) * 0)', n) for n, _, e in deps)
    errs += ' or ' + dep_name('max(jetstream_consumer_num_redelivered{job="nats",is_consumer_leader="true",consumer_name!~"b1-.*"})', "JetStream 재전송(현재)")
    errs += ' or ' + dep_name('sum(increase(jammy_ingest_interest_check_errors_total[1h]))', "interest 확인")
    panels.append(table(
        "의존성: 지연 p95 · 오류", "외부 의존성 호출 p95(수십 ms 이내 정상)와 최근 1시간 오류 건수(0 정상). JetStream 재전송은 gauge라 현재 재전송 대기 수. 카운터가 없으면 '-'.",
        (16, 16, 8, 9), [tgt(p95), tgt(errs)], "dep", {"A": "p95", "B": "오류"},
        overrides=[ov("Value #A", [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 3}, {"id": "thresholds", "value": TH_CELL_LOW(0.1, 0.5)}], "byName"),
                   ov("Value #B", [{"id": "decimals", "value": 0}, {"id": "thresholds", "value": TH_CELL_LOW(1, 10)}], "byName"),
                   ov("dep", [{"id": "displayName", "value": "의존성"}], "byName")],
        sort=("오류", True), key_width=170))

    # Pod anomalies only (R2): restarts in 1h > 0 (value = restarts) or not ready (value -1). One "이상 없음" row when clean.
    restarts = f'sum by (site, pod) (increase(kube_pod_container_status_restarts_total{{{JS},site=~"$site"}}[1h]))'
    notready = f'(min by (site, pod) (kube_pod_container_status_ready{{{JS},site=~"$site"}}) == 0)'
    anomal = f'(({restarts} > 0) or ({notready} * 0 - 1))'
    with_node = (f'label_replace({anomal} * on (site, pod) group_left (node) kube_pod_info{{{JS}}}, '
                 f'"service", "$1", "pod", "jammy-platform-(.+)-[a-z0-9]+-[a-z0-9]+")')
    ok_row = ('label_replace(label_replace(label_replace(vector(0), "service", "이상 없음", "", ""), "node", "-", "", ""), "pod", "-", "", "") '
              f'unless on () count({anomal}) > 0')
    pod_tbl = table(
        "Pod 이상 (재시작 1h > 0 또는 not ready)", "이상 Pod만 표시: 최근 1시간 재시작 수(1 노랑, 3 빨강) 또는 ✗ not ready. 이상이 없으면 '이상 없음' 한 줄. 전체 Pod 표는 Workload Detail. 칸을 누르면 해당 노드·서비스 상세로 이동.",
        (0, 20, 8, 5), [tgt(f'{with_node} or {ok_row}')], "pod", {"A": "재시작 (1h)"},
        overrides=[ov("Value", [{"id": "thresholds", "value": th(OK_BG, (1, WARN), (3, CRIT))}, {"id": "decimals", "value": 0},
                                   {"id": "mappings", "value": [{"type": "value", "options": {
                                       "-1": {"text": "✗ not ready", "color": CRIT, "index": 0},
                                       "0": {"text": "✓", "color": OK_BG, "index": 1}}}]},
                                   {"id": "links", "value": [detail_link("${__data.fields.node} 상세", "${__data.fields.node}", "${__data.fields.service}")]}], "byName"),
                   ov("service", [cell("auto"), {"id": "displayName", "value": "서비스"}], "byName"),
                   ov("node", [cell("auto"), {"id": "displayName", "value": "노드"}], "byName"),
                   ov("site", [{"id": "custom.hidden", "value": True}], "byName")],
        sort=("재시작 (1h)", True), hidden=("pod",))
    pod_tbl["transformations"][2]["options"]["indexByName"] = {"service": 0, "node": 1}
    panels.append(pod_tbl)

    strip = [
        ("NATS A", 'min(gnatsd_healthz_status{job="nats",site="jammy-a"} == bool 0)'),
        ("NATS B", 'min(gnatsd_healthz_status{job="nats",site="jammy-b"} == bool 0)'),
        ("PG A", 'min(pg_up{job="postgres",site="jammy-a"})'),
        ("PG B", 'min(pg_up{job="postgres",site="jammy-b"})'),
        ("Garage", 'min(cluster_healthy{job="garage"})'),
        ("부하기", 'max(time() - jammy_solarsim_last_success_timestamp_seconds{job="solarsim"} < bool 120)'),
        ("SQS", 'max(max by (site) (jammy_dispatcher_lease_active == 1) * on (site) (1 - ((sum by (site) (rate(jammy_dispatcher_sqs_total{result="error"}[10m])) > bool 0) or on (site) (max by (site) (jammy_dispatcher_lease_active == 1) * 0))))'),
        ("경로 A", 'min(probe_success{job="blackbox_path",zone="A"})'),
        ("경로 B", 'min(probe_success{job="blackbox_path",zone="B"})'),
    ]
    panels.append(stat(
        "의존성 상태", "✓ 정상, ✗ 장애, '-' 지표 없음(회색). AWS SQS는 lease를 가진 사이트 dispatcher의 최근 10분 SQS 오류 여부(사이트별 매칭)(직접 도달성 probe는 미수집). 경로 = 관측 서버에서 사이트 호스트까지 ICMP. 부하기 = 부하 발생기(solarsim).",
        (8, 21, 8, 4), [tgt(e, n, instant=True) for n, e in strip], "none", th("text"), color_mode="value",
        text_mode="value_and_name", value_size=14, title_size=10, mappings=copy.deepcopy(STATUS_MAP[:2]) + [
            {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "#808080", "index": 5}}}],
        no_value="-", overrides=[]))
    panels[-1]["fieldConfig"]["defaults"]["mappings"][0]["options"]["1"]["color"] = "green"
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


def infra_optimal():
    global _ids
    _ids = iter(range(1, 200))
    S = 'site=~"$site"'
    node_sel = f'job="node",{S}'
    vm_sel = f'job="node_datavm",{S}'
    fs_t = 'fstype=~"ext4|xfs|btrfs"'
    cpu = lambda j: f'1 - rate(node_cpu_seconds_total{{{j},mode="idle"}}[{RI}])'
    mem = lambda j: f'1 - node_memory_MemAvailable_bytes{{{j}}} / node_memory_MemTotal_bytes{{{j}}}'
    fs = lambda j: f'1 - node_filesystem_avail_bytes{{{j},{fs_t}}} / node_filesystem_size_bytes{{{j},{fs_t}}}'
    both = f'job=~"node|node_datavm",site!="jammy-obs",{S}'
    req_cpu = f'kube_pod_container_resource_requests{{{JS},resource="cpu",{S}}}'
    cr = f'sum(rate(container_cpu_usage_seconds_total{{{JS},container!="",{S}}}[10m])) / sum({req_cpu})'

    panels = [
        kpi("CPU 사용률 (평균)", "Site A·B 호스트·데이터 VM 14대 평균 CPU 사용률. 70% 미만 정상, 85% 이상 여유 없음.", 0,
            f'avg(1 - avg by (site, node) (rate(node_cpu_seconds_total{{{both},mode="idle"}}[{RI}])))', "percentunit",
            TH_LOW(0.7, 0.85), 1),
        kpi("메모리 사용률 (전체)", "호스트·데이터 VM 전체 메모리 사용률(MemAvailable 기준). 75% 미만 정상, 85% 이상 OOM 위험.", 4,
            f'1 - sum(node_memory_MemAvailable_bytes{{{both}}}) / sum(node_memory_MemTotal_bytes{{{both}}})', "percentunit",
            TH_LOW(0.75, 0.85), 1),
        kpi("최대 디스크 사용률", "가장 많이 찬 파일시스템 사용률. 70% 미만 정상, 85% 이상 증설 필요.", 8,
            f'max({fs(both)})', "percentunit", TH_LOW(0.7, 0.85), 1),
        kpi("DB 복제 지연 (최대)", "PostgreSQL replica 중 가장 큰 replay 지연(사이트 내 동기 + Site B 비동기). 10초 미만 정상, 60초 이상 위험.", 12,
            'max(pg_replication_lag_seconds{job="postgres"} and on (db_node) pg_replication_is_replica{job="postgres"} == 1)',
            "s", TH_LOW(10, 60), 1),
        kpi("백업 경과", "마지막 pgBackRest 백업(diff/full) 성공 이후 경과(Site A). 26시간 미만 정상, 50시간 이상 위험. instant 조회이며 지표가 10분 넘게 갱신되지 않으면 '수집 중단'(회색). Site B는 백업 지표 없음.", 16,
            'time() - max(jammy_pgbackrest_last_success_timestamp_seconds{job="node_datavm",type="all"}) and on () (time() - max(timestamp(jammy_pgbackrest_last_success_timestamp_seconds{job="node_datavm",type="all"})) < 600)',
            "s", TH_LOW(26 * 3600, 50 * 3600), 1, no_value="수집 중단"),
        kpi("CPU 사용/요청", "jammy 컨테이너 CPU 사용 ÷ request. 20% 미만은 과다 할당(파랑, 비용 신호이며 장애 아님), 20~80% 적정, 80% 이상 노랑, 100% 이상 빨강.", 20,
            [tgt(f'label_replace(({cr}) < 0.2, "l", "과다 할당", "", "") or label_replace(({cr}) >= 0.2, "l", "사용/요청", "", "")', "{{l}}", instant=True)],
            "percentunit", th(INFO_BLUE, (0.2, "green"), (0.8, "yellow"), (1.0, "red")), 1, text_mode="value_and_name", value_size=22),
    ]

    # Host bars (user ruling 12-10, the PR #28 style): every host, A and B plus the observability hub, sorted desc.
    obs_sel = 'job="node",site="jammy-obs"'
    # The hub belongs to neither site: shown only when both sites are selected (site=All).
    both_sel = 'and on () count(count by (site) (up{site=~"$site",site=~"jammy-a|jammy-b"})) == 2'

    def hosts(e_node, e_vm, e_obs, agg):
        obs = f'label_replace({agg} by (site) ({e_obs}), "h", "관측 · obs", "", "")'
        return f'sort_desc({by_host(e_node, e_vm, agg)} or ({obs} {both_sel}))'
    cpu_avg = lambda j: f'avg by (site) (1 - rate(node_cpu_seconds_total{{{j},mode="idle"}}[{RI}]))'
    cpu_h = (f'sort_desc(label_replace(label_replace(label_replace(label_replace({cpu_avg(node_sel)}, "host", "$1", "site", "(.*)") '
             f'or label_replace(avg by (node, site) (1 - rate(node_cpu_seconds_total{{{vm_sel},mode="idle"}}[{RI}])), "host", "$1", "node", "(.*)"), '
             f'"h", "A · $1", "host", "(.*)"), "h", "B · $1", "host", "(.*-b[12])"), "h", "B · $1", "host", "(jammy-b[12])") '
             f'or (label_replace({cpu_avg(obs_sel)}, "h", "관측 · obs", "", "") {both_sel}))')
    hdesc = ("행 = 호스트(A·/B· = 사이트, 관측 · jammy-obs = 관측 서버, 사이트 선택이 All일 때만). 높은 순. "
             "막대 끝 = 100%. k8s 노드 app-a1은 호스트 jammy-a1 위 VM, db/js/s3-* 는 데이터 VM. 칸이 많으면 패널 안에서 스크롤.")
    panels += [
        bars("머신 CPU", "호스트별 CPU 사용률. 70% 미만 초록, 70% 노랑, 85% 빨강. " + hdesc, (0, 3, 5, 11),
             [tgt(cpu_h, "{{h}}")], "percentunit", TH_LOW(0.7, 0.85), 0, vmax=1),
        bars("머신 메모리", "호스트별 메모리 사용률(MemAvailable 기준). 75% 미만 초록, 75% 노랑, 85% 빨강. " + hdesc, (5, 3, 5, 11),
             [tgt(hosts(mem(node_sel), mem(vm_sel), mem(obs_sel), "max"), "{{h}}")], "percentunit", TH_LOW(0.75, 0.85), 0, vmax=1),
        bars("머신 디스크", "호스트별 가장 많이 찬 파일시스템. 70% 미만 초록, 70% 노랑, 85% 빨강. " + hdesc, (10, 3, 5, 11),
             [tgt(hosts(fs(node_sel), fs(vm_sel), fs(obs_sel), "max"), "{{h}}")], "percentunit", TH_LOW(0.7, 0.85), 0, vmax=1),
    ]

    # Workload matrix (R2): service x node, each cell the worst of CPU/limit, MEM/limit, throttle.
    def worst(n):
        f = f'{JS},container!="",node="{n}"'
        cpu_l = (f'sum by (container) (rate(container_cpu_usage_seconds_total{{{f}}}[{RI}])) / '
                 f'sum by (container) (kube_pod_container_resource_limits{{{JS},resource="cpu"}} * on (site, pod) group_left (node) kube_pod_info{{{JS},node="{n}"}})')
        mem_l = (f'sum by (container) (container_memory_working_set_bytes{{{f}}}) / '
                 f'sum by (container) (kube_pod_container_resource_limits{{{JS},resource="memory"}} * on (site, pod) group_left (node) kube_pod_info{{{JS},node="{n}"}})')
        thr = (f'sum by (container) (rate(container_cpu_cfs_throttled_periods_total{{{f}}}[{RI}])) / '
               f'sum by (container) (rate(container_cpu_cfs_periods_total{{{f}}}[{RI}]))')
        return tgt(f'max by (container) (label_replace({cpu_l}, "m", "cpu", "", "") or label_replace({mem_l}, "m", "mem", "", "") '
                   f'or label_replace({thr}, "m", "thr", "", "")) and on () count(kube_pod_info{{{JS},node="{n}",{S}}}) > 0')
    wnodes = ["app-main", "app-a1", "app-a2", "app-b2"]
    wl = table(
        "워크로드 자원 (서비스 × 노드, 최악값)", "칸 = 그 노드에서 해당 서비스의 CPU/limit, MEM/limit, CPU throttle 비율 중 가장 큰 값. 70% 미만 차분한 초록, 70% 노랑, 90% 빨강. '-' = 그 노드에 배치 없음. 항목별 값(요청 대비 포함)은 칸을 눌러 Workload Detail에서 확인. app-b1에는 jammy pod가 없다.",
        (15, 3, 9, 11), [worst(n) for n in wnodes], "container", dict(zip("ABCD", wnodes)),
        unit="percentunit", thresholds=TH_CELL_LOW(0.7, 0.9), decimals=0,
        overrides=[ov("container", [{"id": "displayName", "value": "서비스"}], "byName")] +
                  [ov(f"Value #{chr(65 + i)}", [{"id": "links", "value": [detail_link(f"{n} · ${{__data.fields.container}} 상세", n)]}], "byName")
                   for i, n in enumerate(wnodes)],
        sort=("container", False), key_width=165, widths={f"Value #{c}": 112 for c in "ABCD"})
    wl["fieldConfig"]["defaults"]["mappings"] = [
        {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "transparent", "index": 0}}}]
    panels.append(wl)

    # App trends (R5): per service by default; split by site·node when one service is selected.
    # Evaluated at the end of the range so the grouping cannot switch in the middle of a graph.
    one = f'count(count by (container) (kube_pod_container_info{{{JS},container=~"$service"}} @ end())) == 1'

    def per_svc(expr_by, unit, title, desc, x):
        a = short_svc(f'sum by (container) ({expr_by})') + f' unless on () ({one})'
        b = site(f'sum by (site, node, container) ({expr_by})') + f' and on () ({one})'
        return ts(title, desc, (x, 14, 6, 5), [tgt(a, "{{container}}"), tgt(b, "{{s}} · {{node}}")], unit,
                  [*SVC_OV, *NODE_OV])

    cf = f'{JS},container!="",container=~"$service",{S}'
    panels += [
        per_svc(f'rate(container_cpu_usage_seconds_total{{{cf}}}[{RI}])', "short", "앱 CPU (cores, 사이트 합)",
                "서비스별 CPU 사용 코어(선택한 사이트 합). instr-api = instruction-api, op-dash = operator-dashboard, publisher = portal-publisher. $service에서 서비스 하나를 고르면 사이트·노드별로 나뉜다. 낮고 평탄할수록 여유.", 0),
        per_svc(f'container_memory_working_set_bytes{{{cf}}}', "bytes", "앱 메모리 (사이트 합)",
                "서비스별 working set 메모리(선택한 사이트 합). 서비스 하나를 고르면 노드별. 계속 증가하면 누수 의심.", 6),
    ]
    thr_a = (f'sum by (container) (rate(container_cpu_cfs_throttled_periods_total{{{cf}}}[{RI}])) / '
             f'sum by (container) (rate(container_cpu_cfs_periods_total{{{cf}}}[{RI}]))')
    thr_b = site(f'sum by (site, node, container) (rate(container_cpu_cfs_throttled_periods_total{{{cf}}}[{RI}])) / '
                 f'sum by (site, node, container) (rate(container_cpu_cfs_periods_total{{{cf}}}[{RI}]))')
    panels.append(ts("CPU throttling (%, 사이트 합)", "CPU limit 때문에 멈춘 CFS 구간 비율(서비스별, 선택한 사이트 합). 5% 미만 정상, 계속 20% 넘으면 limit 상향 검토. 서비스 하나를 고르면 사이트·노드별. instr-api = instruction-api, op-dash = operator-dashboard, publisher = portal-publisher.",
                     (12, 14, 6, 5), [tgt(short_svc(thr_a) + f' unless on () ({one})', "{{container}}"), tgt(f'{thr_b} and on () ({one})', "{{s}} · {{node}}")],
                     "percentunit", [*SVC_OV, *NODE_OV], softmax=0.1))
    panels.append(ts("경로 RTT (관측 서버 → 호스트)", "관측 서버에서 각 사이트 호스트까지 ICMP 왕복 지연. 낮고 평탄할수록 좋음. 선이 끊기면 도달 실패. 사이트별 도달 여부는 DR·HA의 '경로' 열.",
                     (18, 14, 6, 5), [tgt(f'max by (hostname, zone) (probe_icmp_duration_seconds{{job="blackbox_path",phase="rtt",{S}}})', "{{zone}} · {{hostname}}")],
                     "s", [color_ov(f"/{h}/", c) for h, c in HOST_COLOR.items()]))

    # Data tier row (C4 per-column polarity).
    pg = table(
        "PostgreSQL: 역할·연결·캐시", "역할(primary/replica), 연결 사용률(높을수록 나쁨: 70% 노랑, 90% 빨강), 캐시 적중률(낮을수록 나쁨: 95% 미만 노랑, 90% 미만 빨강), 초당 커밋(primary 처리율, 색 없음).",
        (0, 19, 6, 6),
        [tgt('max by (db_node) (pg_replication_is_replica{job="postgres"})'),
         tgt('sum by (db_node) (pg_stat_activity_count{job="postgres"}) / max by (db_node) (pg_settings_max_connections{job="postgres"})'),
         tgt('sum by (db_node) (pg_stat_database_blks_hit{job="postgres",datname="jammy"}) / (sum by (db_node) (pg_stat_database_blks_hit{job="postgres",datname="jammy"}) + sum by (db_node) (pg_stat_database_blks_read{job="postgres",datname="jammy"}))'),
         tgt(f'sum by (db_node) (rate(pg_stat_database_xact_commit{{job="postgres",datname="jammy"}}[{RI}]))')],
        "db_node", {"A": "역할", "B": "연결", "C": "캐시", "D": "커밋/s"},
        unit="percentunit", decimals=0,
        overrides=[ov("db_node", [{"id": "displayName", "value": "DB"}, {"id": "mappings", "value": DB_NAMES}], "byName"),
                   ov("Value #A", [cell("auto"), {"id": "mappings", "value": [{"type": "value", "options": {
                       "0": {"text": "primary", "index": 0}, "1": {"text": "replica", "index": 1}}}]}], "byName"),
                   ov("Value #B", [{"id": "thresholds", "value": TH_CELL_LOW(0.7, 0.9)}], "byName"),
                   ov("Value #C", [{"id": "thresholds", "value": TH_CELL_HIGH(0.9, 0.95)}, {"id": "decimals", "value": 1}], "byName"),
                   ov("Value #D", [cell("auto"), {"id": "unit", "value": "short"}, {"id": "decimals", "value": 1}], "byName")],
        sort=("db_node", False), key_width=95, widths={"Value #A": 75, "Value #B": 60, "Value #C": 70})
    panels.append(pg)

    panels.append(stat(
        "DB·WAL·백업", "WAL 아카이브 경과(10분 미만 정상, 1시간 이상 위험), pgBackRest 백업 실패 유닛 수(현재 상태, 0 정상), 마지막 full 백업 경과, 사이트별 DB 크기. 경과 값은 instant 조회이며 수집이 멈추면 No data(회색).",
        (6, 19, 6, 6),
        [tgt(f'max(pg_stat_archiver_last_archive_age{{job="postgres"}} and on (db_node) pg_replication_is_replica{{job="postgres"}} == 0) {WAL_GUARD}', "WAL 아카이브 경과", instant=True),
         tgt('max(jammy_pgbackrest_backup_unit_failed{job="node_datavm"})', "백업 실패 유닛", instant=True),
         tgt('time() - max(jammy_pgbackrest_last_success_timestamp_seconds{job="node_datavm",type="full"}) and on () (time() - max(timestamp(jammy_pgbackrest_last_success_timestamp_seconds{job="node_datavm"})) < 600)', "full 백업 경과", instant=True),
         tgt(site('max by (site) (pg_database_size_bytes{job="postgres",datname="jammy"})'), "{{s}} DB", instant=True)],
        "none", th("green", (1, "red")), 0, color_mode="value", text_mode="value_and_name", value_size=16, title_size=11,
        no_value="No data",
        overrides=[ov("WAL 아카이브 경과", [{"id": "unit", "value": "s"}, {"id": "thresholds", "value": TH_LOW(600, 3600)}], "byName"),
                   ov("full 백업 경과", [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0}, {"id": "thresholds", "value": TH_LOW(8 * 86400, 15 * 86400)}], "byName"),
                   ov("/DB$/", [{"id": "unit", "value": "bytes"}, {"id": "decimals", "value": 1}, {"id": "color", "value": {"mode": "fixed", "fixedColor": "text"}}])]))

    panels.append(stat(
        "JetStream 저장·적체", "사이트별 JetStream 저장량(MB, 같은 단위), consumer 적체(leader 기준 stream·consumer별 최대값을 더함, 1000 이상 노랑), A→B source 복제 지연(건), 사이트별 NATS 수신 메시지/s(색 없음).",
        (12, 19, 6, 6),
        [tgt(site('sum by (site) (jetstream_stream_total_bytes{job="nats",is_stream_leader="true"}) / 1e6'), "{{s}} 저장 MB", instant=True),
         tgt('sum(max by (site, stream_name, consumer_name) (jetstream_consumer_num_pending{job="nats",is_consumer_leader="true",consumer_name=~"processor|archiver"} + jetstream_consumer_num_ack_pending{job="nats",is_consumer_leader="true",consumer_name=~"processor|archiver"}))', "A 적체", instant=True),
         tgt('max(jetstream_stream_source_lag{job="nats",site="jammy-b"})', "A→B 지연", instant=True),
         tgt(site(f'sum by (site) (rate(gnatsd_varz_in_msgs{{job="nats"}}[{RI}]))'), "{{s}} 수신/s", instant=True)],
        "none", th("green", (1000, "yellow"), (10000, "red")), 0, color_mode="value", text_mode="value_and_name",
        value_size=16, title_size=11,
        overrides=[ov("/저장 MB|수신/", [{"id": "decimals", "value": 1}, {"id": "color", "value": {"mode": "fixed", "fixedColor": "text"}}])]))

    sto = base("bargauge", "저장소 용량",
               "Garage /data, PVC, JetStream 저장소 사용률(사이트별). 70% 미만 정상, 85% 이상 증설 필요. airflow PVC 제외.",
               (18, 19, 6, 6),
               [tgt('max by (node) (1 - node_filesystem_avail_bytes{job="node_datavm",node="s3-main",mountpoint="/data"} / node_filesystem_size_bytes{job="node_datavm",node="s3-main",mountpoint="/data"})', "Site A · Garage /data", instant=True),
                tgt(site('max by (site, persistentvolumeclaim) (kubelet_volume_stats_used_bytes{namespace!~"airflow.*"} / kubelet_volume_stats_capacity_bytes{namespace!~"airflow.*"})'), "{{s}} · {{persistentvolumeclaim}}", instant=True),
                tgt(site('max by (site) (jetstream_server_total_message_bytes{job="nats"} / jetstream_server_max_storage{job="nats"})'), "{{s}} · JetStream", instant=True)],
               "percentunit", thresholds=TH_LOW(0.7, 0.85), decimals=0)
    sto["fieldConfig"]["defaults"].update({"min": 0, "max": 1})
    sto["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}, "orientation": "horizontal",
                      "displayMode": "basic", "valueMode": "color", "namePlacement": "left", "showUnfilled": True,
                      "sizing": "auto", "minVizHeight": 8, "minVizWidth": 8, "maxVizHeight": 300,
                      "text": {"titleSize": 12, "valueSize": 12}}
    panels.append(sto)
    return panels


# =================================================================== Workload Detail
def workload_detail():
    global _ids
    _ids = iter(range(1, 200))
    S = 'site=~"$site"'
    pf = f'{JS},container!="",container=~"$service",node=~"$node",pod=~"$pod",{S}'
    info = f'kube_pod_info{{{JS},node=~"$node",pod=~"$pod",{S}}}'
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
    panels += [
        ts("노드 CPU (사용/할당 가능)", "k8s 노드에서 모든 컨테이너 CPU 사용 ÷ 할당 가능 CPU. 70% 미만 정상.", (0, y, 6, 6),
           [tgt(nsite(f'sum by (node) (rate(container_cpu_usage_seconds_total{{container!="",node=~"$node",{S}}}[{RI}])) / {alloc("cpu")}'), "{{s}} · {{node}}")],
           "percentunit", NODE_OV),
        ts("노드 메모리 (사용/할당 가능)", "k8s 노드의 컨테이너 working set ÷ 할당 가능 메모리. 75% 미만 정상.", (6, y, 6, 6),
           [tgt(nsite(f'sum by (node) (container_memory_working_set_bytes{{container!="",node=~"$node",{S}}}) / {alloc("memory")}'), "{{s}} · {{node}}")],
           "percentunit", NODE_OV),
        ts("호스트 디스크 (노드가 올라간 호스트)", "app-X 노드가 올라간 호스트 jammy-X의 가장 많이 찬 파일시스템. 70% 미만 정상.", (12, y, 6, 6),
           [tgt(nsite(host.format(e='max by (site) (1 - node_filesystem_avail_bytes{job="node",fstype=~"ext4|xfs|btrfs",site=~"$site"} / node_filesystem_size_bytes{job="node",fstype=~"ext4|xfs|btrfs",site=~"$site"})') + ' and on (node) kube_node_info{node=~"$node"}'), "{{s}} · {{node}} 호스트")],
           "percentunit", NODE_OV),
        ts("호스트 NIC 수신", "app-X 노드가 올라간 호스트 jammy-X의 물리 NIC 수신 처리량.", (18, y, 6, 6),
           [tgt(nsite(host.format(e=f'sum by (site) (rate(node_network_receive_bytes_total{{job="node",device=~"en.*|wl.*|eth.*",{S}}}[{RI}]))') + ' and on (node) kube_node_info{node=~"$node"}'), "{{s}} · {{node}} 호스트")],
           "Bps", NODE_OV),
    ]
    y += 6

    row("2. 노드의 Pod")
    ready = f'min by (site, pod, container) (kube_pod_container_status_ready{{{JS},container=~"$service",{S}}}) {jn}'
    restarts = f'sum by (site, pod, container) (increase(kube_pod_container_status_restarts_total{{{JS},container=~"$service",{S}}}[1h])) {jn}'
    age = f'(time() - max by (site, pod) (kube_pod_start_time{{{JS},{S}}})) {jn} * on (site, pod) group_left (container) max by (site, pod, container) (kube_pod_container_info{{{JS},container=~"$service"}})'
    cpu_u = f'rate(container_cpu_usage_seconds_total{{{pf}}}[{RI}])'
    mem_u = f'container_memory_working_set_bytes{{{pf}}}'
    # build ratio targets explicitly to keep selectors readable
    def res_sel(kind, r):
        return f'kube_pod_container_resource_{kind}{{{JS},resource="{r}",container=~"$service",{S}}}'
    targets = [tgt(ready), tgt(restarts), tgt(age),
               tgt(f'sum by (site, pod, container) ({cpu_u}) / sum by (site, pod, container) ({res_sel("limits", "cpu")})'),
               tgt(f'sum by (site, pod, container) ({mem_u}) / sum by (site, pod, container) ({res_sel("limits", "memory")})'),
               tgt(f'sum by (site, pod, container) ({cpu_u}) / sum by (site, pod, container) ({res_sel("requests", "cpu")})'),
               tgt(f'sum by (site, pod, container) ({mem_u}) / sum by (site, pod, container) ({res_sel("requests", "memory")})'),
               tgt(f'sum by (site, pod, container) (rate(container_cpu_cfs_throttled_periods_total{{{pf}}}[{RI}])) / sum by (site, pod, container) (rate(container_cpu_cfs_periods_total{{{pf}}}[{RI}]))')]
    for t in targets:
        # Row key = pod / container (one pod can hold several containers); the common "jammy-platform-" prefix is cut.
        t["expr"] = f'label_replace(label_join({t["expr"]}, "pc", " / ", "pod", "container"), "pc", "$1", "pc", "jammy-platform-(.*)")'
    pods = table("Pod 목록 (노드·서비스별)", "전체 jammy Pod. ready ✓/✗, 최근 1시간 재시작, 나이, CPU·MEM의 limit 대비와 request 대비, CPU throttle. limit 대비 70% 노랑·90% 빨강. request 대비는 색 없음(20% 미만은 과다 할당 신호).",
                 (0, y, 24, 14), targets, "pc",
                 {"A": "ready", "B": "재시작 1h", "C": "나이", "D": "CPU/limit", "E": "MEM/limit", "F": "CPU/req", "G": "MEM/req", "H": "throttle"},
                 unit="percentunit", thresholds=TH_CELL_LOW(0.7, 0.9), decimals=0,
                 overrides=[ov("Value #A", [{"id": "mappings", "value": STATUS_MAP}], "byName"),
                            ov("Value #B", [{"id": "unit", "value": "none"}, {"id": "thresholds", "value": th(OK_BG, (1, WARN), (3, CRIT))}], "byName"),
                            ov("Value #C", [{"id": "unit", "value": "s"}, cell("auto")], "byName"),
                            ov("Value #F", [cell("auto")], "byName"), ov("Value #G", [cell("auto")], "byName"),
                            ov("Value #H", [{"id": "thresholds", "value": TH_CELL_LOW(0.05, 0.2)}], "byName"),
                            ov("container 1", [cell("auto"), {"id": "displayName", "value": "서비스"}], "byName"),
                            ov("node 1", [cell("auto"), {"id": "displayName", "value": "노드"}, {"id": "mappings", "value": NODE_NAMES}], "byName"),
                            ov("pc", [{"id": "displayName", "value": "Pod / 컨테이너"}], "byName"),
                            ov("/^(site|container|node|pod) [1-9]$/", [{"id": "custom.hidden", "value": True}]),
                            ov("/^(container|node) 1$/", [{"id": "custom.hidden", "value": False}])],
                 sort=("CPU/limit", True), key_width=395, hidden=("site 1",))
    panels.append(pods)
    y += 14

    row("3. Pod별 CPU·메모리·throttling (서비스별 반복, 상위 8 Pod)")
    rp = f'{JS},container="$service",node=~"$node",pod=~"$pod",{S}'
    rep = []
    rep.append(ts("$service · CPU (cores)", "Pod별 CPU 사용 코어. 조회 구간 끝 시점의 상위 8 Pod를 구간 전체에 표시(선이 중간에 바뀌지 않음). 노드·pod 이름은 범례.", (0, y, 8, 7),
                  [tgt(nsite(f'sum by (node, pod) (rate(container_cpu_usage_seconds_total{{{rp}}}[{RI}])) and on (pod) topk(8, sum by (pod) (rate(container_cpu_usage_seconds_total{{{rp}}}[{RI}] @ end())))'), "{{s}} · {{node}} · {{pod}}")], "short", NODE_OV))
    rep.append(ts("$service · 메모리", "Pod별 working set 메모리, 상위 8개.", (8, y, 8, 7),
                  [tgt(nsite(f'sum by (node, pod) (container_memory_working_set_bytes{{{rp}}}) and on (pod) topk(8, sum by (pod) (container_memory_working_set_bytes{{{rp}}} @ end()))'), "{{s}} · {{node}} · {{pod}}")], "bytes", NODE_OV))
    rep.append(ts("$service · CPU throttling", "Pod별 CFS throttle 비율, 상위 8개. 5% 미만 정상.", (16, y, 8, 7),
                  [tgt(nsite(f'(sum by (node, pod) (rate(container_cpu_cfs_throttled_periods_total{{{rp}}}[{RI}])) / sum by (node, pod) (rate(container_cpu_cfs_periods_total{{{rp}}}[{RI}]))) and on (pod) topk(8, sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{{{rp}}}[{RI}] @ end())))'), "{{s}} · {{node}} · {{pod}}")],
                  "percentunit", NODE_OV, softmax=0.1))
    for p in rep:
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
           [tgt(nsite(f'sum by (node, service) (rate({http}_count{{{asel}}}[{RI}])) * 60 {top8}'), "{{s}} · {{node}} · {{service}}")], "suffix:/min", NODE_OV),
        ts("HTTP p95 (성공, 노드·서비스별)", "노드·서비스별 성공 요청 p95. 0.5초 미만 정상.", (8, y, 8, 7),
           [tgt(nsite(f'histogram_quantile(0.95, sum by (node, service, le) (rate({http}_bucket{{{asel},http_route!="unmatched",http_response_status_code!~"5.."}}[{RI}]))) {top8}'), "{{s}} · {{node}} · {{service}}")], "s", NODE_OV),
        ts("Processor 처리 지연 (5분 최대)", "processor가 커밋한 배치의 수신 후 반영까지 걸린 시간(jammy_processor_lag_seconds), 5분 구간 최대값. 수 초 이내 정상, 계속 오르면 처리 정체.", (16, y, 8, 7),
           [tgt(nsite(f'max by (node, pod) (max_over_time(jammy_processor_lag_seconds{{{S},node=~"$node",pod=~"$pod"}}[5m]))'), "{{s}} · {{node}} · {{pod}}")], "s", NODE_OV),
    ]
    y += 7
    panels += [
        ts("이벤트당 바이트", "이벤트 1건당 수신(압축 전송) 바이트와 S3 저장 바이트, 노드별. 낮을수록 효율적(오버뷰에서 이동, R7).", (0, y, 12, 7),
           [tgt(nsite(f'sum by (node) (rate(jammy_ingest_bytes_total{{kind="wire",{S},node=~"$node"}}[10m])) / (sum by (node) (rate(jammy_ingest_events_total{{result="accepted",{S},node=~"$node"}}[10m])) > 0)'), "{{s}} · {{node}} · 수신"),
            tgt(f'sum(rate(jammy_archiver_upload_bytes_total{{{S}}}[10m])) / (sum(rate(jammy_ingest_events_total{{result="accepted",{S}}}[10m])) > 0)', "전체 · 저장")],
           "bytes", NODE_OV),
        ts("Processor 대기 · Archiver 미확인 (건)", "노드별 processor consumer 대기와 archiver ack 대기 메시지. 0 근처 정상.", (12, y, 12, 7),
           [tgt(nsite(f'sum by (node) (jammy_processor_consumer_pending{{{S},node=~"$node"}})'), "{{s}} · {{node}} · processor"),
            tgt(nsite(f'sum by (node) (jammy_archiver_unacked_messages{{{S},node=~"$node"}})'), "{{s}} · {{node}} · archiver")],
           "none", NODE_OV),
    ]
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
    panels = [
        kpi("활성 사이트", "dispatcher site lease를 가진 사이트(jammy_dispatcher_lease_active, 간접 지표). DynamoDB lease holder·epoch 직접 지표는 미수집. lease 보유자가 없으면 '보유자 없음'.", 0,
            [tgt(site('max by (site) (jammy_dispatcher_lease_active == 1)'), "{{s}}", instant=True)], "none",
            th("text"), text_mode="name", no_value="보유자 없음", value_size=26),
        kpi("Standby(B) 인계 준비", "Site B 필수 구성요소가 모두 준비됐는지: instruction-api·operator-dashboard ready, PostgreSQL(db-b2) up, NATS(js-b1) up, A→B 스트림 source 4개, B 수용 여력 0% 이상(A 서비스 요청을 B 워커가 다 받을 수 있음). 6개가 모두 수집되고 정상일 때만 ✓ 준비, 하나라도 없거나 비정상이면 ✗ 미준비(누락을 준비로 보지 않는다). dispatcher 등 DR 대기 서비스는 failover 때 기동하므로 포함하지 않는다.", 4,
            standby_ready, "none", th("red", (1, "green")), mappings=[
                {"type": "value", "options": {"1": {"text": "✓ 준비", "color": "green", "index": 0},
                                              "0": {"text": "✗ 미준비", "color": "red", "index": 1}}}], no_value="No data"),
        kpi("RPO · PG (A→B)", "Site B replica(db-b2)가 마지막 WAL을 반영한 뒤 경과(초). 사이트 간 비동기 복제라 이 값이 현재 PG 데이터 손실 상한에 가깝다. 10초 미만 정상, 60초 이상 위험.", 8,
            'max(pg_replication_last_replay_seconds{job="postgres",site="jammy-b"})', "s", TH_LOW(10, 60), 1, no_value="No data"),
        kpi("RPO · JetStream (A→B)", "Site B js-b1 source 스트림 4개의 A 대비 밀린 메시지 수 최대값(건, 시간 단위 아님). 0 정상, 100 이상 노랑, 1000 이상 빨강.", 12,
            'max(jetstream_stream_source_lag{job="nats",site="jammy-b"})', "none", TH_LOW(100, 1000), 0, no_value="No data"),
        kpi("백업 경과 (A)", "pgBackRest 마지막 성공 백업(diff/full) 이후 경과, Site A. 26시간 미만 정상, 50시간 이상 위험. 수집이 10분 넘게 멈추면 '수집 중단'(회색). Site B 백업 지표 없음.", 16,
            'time() - max(jammy_pgbackrest_last_success_timestamp_seconds{job="node_datavm",type="all"}) and on () (time() - max(timestamp(jammy_pgbackrest_last_success_timestamp_seconds{job="node_datavm",type="all"})) < 600)',
            "s", TH_LOW(26 * 3600, 50 * 3600), 1, no_value="수집 중단"),
        kpi("WAL 아카이브 경과 (A)", "primary(db-main)가 마지막 WAL을 아카이브한 뒤 경과. 10분 미만 정상, 1시간 이상 위험. Site B는 지표 없음.", 20,
            f'max(pg_stat_archiver_last_archive_age{{job="postgres"}} and on (db_node) pg_replication_is_replica{{job="postgres"}} == 0) {WAL_GUARD}',
            "s", TH_LOW(600, 3600), 0, no_value="수집 중단"),
    ]

    # Site readiness matrix: rows site, columns component (C2 symbols, S-B1 expected states).
    def dep_state(d, label):
        spec0 = f'max by (site) (kube_deployment_spec_replicas{{{JS},deployment=~"jammy-platform-{d}"}} == 0) * 0'
        # replicas 0: "DR 대기" in normal mode, 0 (red) in failover mode where both sites' scaled-down services matter.
        e = (f'max by (site) (kube_deployment_status_replicas_ready{{{JS},deployment=~"jammy-platform-{d}"}} > bool 0 '
             f'and on (site, deployment) kube_deployment_spec_replicas{{{JS},deployment=~"jammy-platform-{d}"}} > 0) '
             f'or ({spec0} - 1 unless on () {B_ACTIVE}) or ({spec0} and on () {B_ACTIVE})')
        absent_b = f'label_replace({by_mode("vector(-1)", "vector(0)")}, "site", "jammy-b", "", "")'
        return tgt(bys(f'{e} or {absent_b}' if label in DR_STANDBY else e), label)
    comps = [("instruction-api", "instruction-api"), ("operator-dashboard", "operator-dashboard"), ("dispatcher", "dispatcher"),
             ("ingest-a[12]", "ingest"), ("processor", "processor"), ("archiver-a[12]", "archiver"),
             ("portal-publisher", "portal-publisher"), ("portal-web", "portal-web")]
    tg = [dep_state(d, n) for d, n in comps]
    # Percent (x100) so the value never falls into the status mapping range 0.01-0.99.
    tg += [tgt(bys(f'label_replace({B_HEADROOM} * 100, "site", "jammy-b", "", "")'))]
    tg += [tgt(bys('min by (site) (pg_up{job="postgres"})')),
           tgt(bys('min by (site) (up{job="nats"})')),
           tgt(bys('min by (site) (up{job="garage"}) or label_replace(vector(-2), "site", "jammy-b", "", "")')),
           tgt('min by (s) (' + host_site('probe_success{job="blackbox_path"}') + ')')]
    names = [n for _, n in comps] + ["B 수용 여력", "PostgreSQL", "NATS", "Garage S3", "경로"]
    rename = {chr(65 + i): n for i, n in enumerate(names)}
    mtx = table("사이트 준비 상태 (구성요소 × 사이트)",
                "✓ 동작(ready), ✗ 장애, ◇ DR 대기 = 지금 꺼져 있고 failover 때 Site B에서 기동, '- 없음' = 설계상 없음(Site B Garage). 평상시 Site B의 ingest·processor·archiver·publisher·portal-web·dispatcher는 DR 대기. failover 모드(Site B가 lease 보유 또는 B dispatcher replicas > 0)에서는 빠지거나 replicas 0인 칸이 ✗. B 수용 여력 = Site B 워커 노드(app-b1·app-b2) 할당 가능 CPU·메모리에서 Site A jammy 요청 합(최근 1일 최대)을 뺀 남는 비율, CPU·메모리 중 작은 값. 0% 미만이면 B가 A 서비스를 다 못 올린다(빨강), 20% 미만 노랑. b1/b2의 jammy 밖 워크로드는 failover 때 내려가므로 계산·판정에서 제외. js-b2 VM은 설계상 꺼져 있어 표시하지 않는다.",
                (0, 3, 24, 5), tg, "s", rename, mappings=STATUS_MAP,
                overrides=[ov("s", [{"id": "displayName", "value": "사이트"}], "byName"),
                           ov("Value #I", [{"id": "unit", "value": "percent"}, {"id": "decimals", "value": 0},
                                           {"id": "thresholds", "value": th(CRIT, (0, WARN), (20, OK_BG))}], "byName")],
                sort=("s", False), key_width=90, widths={f"Value #{chr(65 + i)}": 136 for i in range(len(names))})
    panels.append(mtx)

    tl = base("state-timeline", "리더·리스 위치", "dispatcher pod별 리더 여부(노드)와 Site B dispatcher. 파랑 = 리더(lease 보유), 회색 = 대기, 남색 = Site B dispatcher DR 대기(replicas 0, failover 때 기동). failover 후에는 Site B dispatcher pod가 리더 행으로 나타난다. 리더가 한 노드에서 계속 파랑이면 정상. lease epoch·holder 변경 이력은 미수집.",
              (0, 8, 8, 9),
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

    lag = 'max by (db_node) (label_replace(max by (slot_name) (pg_stat_replication_pg_wal_lsn_diff{job="postgres",state="streaming"}), "db_node", "db-$1", "slot_name", "db_(.*)"))'
    panels.append(table(
        "PostgreSQL 복제", "역할, up, replay 지연(초: 10 노랑, 60 빨강), primary 기준 WAL 차이(bytes, 16MB 노랑). db-a1·db-a2는 사이트 내 동기, db-b2는 사이트 간 비동기.",
        (8, 8, 8, 9),
        [tgt('max by (db_node) (pg_replication_is_replica{job="postgres"})'),
         tgt('max by (db_node) (pg_up{job="postgres"})'),
         tgt('max by (db_node) (pg_replication_last_replay_seconds{job="postgres"} and on (db_node) pg_replication_is_replica{job="postgres"} == 1)'),
         tgt(lag)],
        "db_node", {"A": "역할", "B": "상태", "C": "replay 지연", "D": "WAL 차이"},
        overrides=[ov("db_node", [{"id": "displayName", "value": "DB"}, {"id": "mappings", "value": DB_NAMES}], "byName"),
                   ov("Value #A", [cell("auto"), {"id": "mappings", "value": [{"type": "value", "options": {
                       "0": {"text": "primary (A)", "index": 0}, "1": {"text": "replica", "index": 1}}}]}], "byName"),
                   ov("Value #B", [{"id": "mappings", "value": STATUS_MAP}], "byName"),
                   ov("Value #C", [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 1}, {"id": "thresholds", "value": TH_CELL_LOW(10, 60)}], "byName"),
                   ov("Value #D", [{"id": "unit", "value": "bytes"}, {"id": "thresholds", "value": TH_CELL_LOW(16e6, 256e6)}], "byName")],
        sort=("db_node", False), key_width=90, widths={"Value #A": 95, "Value #B": 55}))

    bk = table(
        "pgBackRest 백업 (Site A)", "노드별 repo 상태(info ok), 실패 유닛(현재 상태), 마지막 full·diff 성공 경과. full은 8일 노랑·15일 빨강, diff는 26시간 노랑·50시간 빨강. repo1에는 12-05 이후 full 백업이 없다(있는 그대로 표시). Site B(db-b2) 백업 지표 없음.",
        (16, 8, 8, 9),
        [tgt('min by (node) (jammy_pgbackrest_info_ok)'),
         tgt('max by (node) (jammy_pgbackrest_backup_unit_failed)'),
         tgt(f'time() - max by (node) (jammy_pgbackrest_last_success_timestamp_seconds{{type="full"}}) {BK_GUARD}'),
         tgt(f'time() - max by (node) (jammy_pgbackrest_last_success_timestamp_seconds{{type="diff"}}) {BK_GUARD}')],
        "node", {"A": "repo", "B": "실패", "C": "full 경과", "D": "diff 경과"},
        overrides=[ov("node", [{"id": "displayName", "value": "노드"}], "byName"),
                   ov("Value #A", [{"id": "mappings", "value": STATUS_MAP}], "byName"),
                   ov("Value #B", [{"id": "thresholds", "value": th(OK_BG, (1, CRIT))}, {"id": "mappings", "value": [
                       {"type": "value", "options": {"0": {"text": "✓ 0", "index": 0}}}]}], "byName"),
                   ov("Value #C", [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0}, {"id": "thresholds", "value": TH_CELL_LOW(8 * 86400, 15 * 86400)}], "byName"),
                   ov("Value #D", [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0}, {"id": "thresholds", "value": TH_CELL_LOW(26 * 3600, 50 * 3600)}], "byName")],
        sort=("node", False), key_width=75, widths={"Value #A": 55, "Value #B": 55})
    panels.append(bk)

    js = table(
        "JetStream 미러 (A → B)", "Site B가 source로 복제하는 스트림 4개: A·B 메시지 수, A→B 지연(건, 0 정상), Site B consumer 대기. evt-* 스트림은 현재 비어 있다.",
        (0, 17, 8, 8),
        [tgt('max by (stream_name) (jetstream_stream_total_messages{job="nats",site="jammy-a",is_stream_leader="true"}) and on (stream_name) jetstream_stream_source_lag{site="jammy-b"}'),
         tgt('max by (stream_name) (jetstream_stream_total_messages{job="nats",site="jammy-b"}) and on (stream_name) jetstream_stream_source_lag{site="jammy-b"}'),
         tgt('max by (stream_name) (jetstream_stream_source_lag{job="nats",site="jammy-b"})'),
         tgt('sum by (stream_name) (jetstream_consumer_num_pending{job="nats",site="jammy-b"})')],
        "stream_name", {"A": "A 메시지", "B": "B 메시지", "C": "A→B 지연", "D": "B 대기"},
        thresholds=TH_CELL_LOW(100, 1000), decimals=0,
        overrides=[ov("stream_name", [{"id": "displayName", "value": "스트림"}], "byName"),
                   ov("Value #A", [cell("auto")], "byName"), ov("Value #B", [cell("auto")], "byName")],
        sort=("A→B 지연", True), key_width=140, widths={"Value #A": 85, "Value #B": 85, "Value #C": 90})
    panels.append(js)

    panels.append(stat(
        "객체 저장 (S3 / Garage)", "Garage(s3-main, Site A) 상태와 /data 사용률, 사이트별 archiver 업로드 파일/min. Site B archiver는 평상시 꺼져 있어 'DR 대기'(failover 때 기동). 최신 객체 경과(S3 RPO)는 미수집.",
        (8, 17, 5, 8),
        [tgt('min(up{job="garage"})', "Garage A", instant=True),
         tgt('max(1 - node_filesystem_avail_bytes{job="node_datavm",node="s3-main",mountpoint="/data"} / node_filesystem_size_bytes{job="node_datavm",node="s3-main",mountpoint="/data"})', "Garage /data", instant=True),
         tgt(f'sum(rate(jammy_archiver_files_total{{result="ok",site="jammy-a"}}[{RI}])) * 60', "A 업로드/min", instant=True),
         tgt(f'sum(rate(jammy_archiver_files_total{{result="ok",site="jammy-b"}}[{RI}])) * 60 or {by_mode("vector(-1)", "vector(0)")}', "B 업로드", instant=True)],
        "none", th("text"), 1, color_mode="value", text_mode="value_and_name", value_size=16, title_size=11,
        orientation="horizontal",
        overrides=[ov("Garage A", [{"id": "mappings", "value": [{"type": "value", "options": {"1": {"text": "✓", "color": "green", "index": 0}, "0": {"text": "✗ 장애", "color": "red", "index": 1}}}]}], "byName"),
                   ov("Garage /data", [{"id": "unit", "value": "percentunit"}, {"id": "decimals", "value": 0}, {"id": "thresholds", "value": TH_LOW(0.7, 0.85)}, {"id": "color", "value": {"mode": "thresholds"}}], "byName"),
                   ov("B 업로드", [{"id": "mappings", "value": [{"type": "value", "options": {"-1": {"text": "DR 대기", "color": STANDBY, "index": 0}}}]}], "byName")]))

    panels.append(ts("WAN 경로 RTT", "관측 서버(jammy-obs)에서 각 사이트 호스트까지 ICMP RTT. A↔B 직접 경로와 AWS SQS 도달성은 미수집.",
                     (13, 17, 6, 8),
                     [tgt('max by (hostname, zone) (probe_icmp_duration_seconds{job="blackbox_path",phase="rtt"})', "{{zone}} · {{hostname}}")],
                     "s", [color_ov(f"/{h}/", c) for h, c in HOST_COLOR.items()]))

    panels.append(stat("리더 전환 (1h)", "dispatcher 리더 전환 횟수(jammy_dispatcher_leader_transitions_total{kind}). PR #81이 Site A에 아직 배포되지 않아 시리즈가 없다.",
                       (19, 17, 5, 3), [tgt('sum(increase(jammy_dispatcher_leader_transitions_total[1h]))', "전환", instant=True)],
                       "none", th("#808080", (1, "yellow")), 0, color_mode="value", value_size=18, title_size=11,
                       no_value="Site A 미배포(#81)"))
    panels[-1]["fieldConfig"]["defaults"]["color"] = {"mode": "thresholds"}
    gaps = ["DynamoDB lease epoch/holder", "writeFence 상태", "마지막 failover 시각", "A↔B 직접 경로", "AWS SQS 도달성", "최신 S3 객체 경과"]
    cells = "".join(f'<div style="background:#2a2a2a;color:#9a9a9a;border-radius:3px;padding:2px 6px;margin:1px 0;font-size:11px">미수집: {g}</div>' for g in gaps)
    panels.append({"id": next(_ids), "type": "text", "title": "미수집 DR 신호",
                   "description": "RPO/RTO 판단에 필요하지만 아직 수집하지 않는 신호. 이 PR은 scrape·앱을 바꾸지 않는다.",
                   "gridPos": {"x": 19, "y": 20, "w": 5, "h": 5},
                   "options": {"mode": "html", "content": cells}})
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
    nav = [dash_link("Service Health", "jammy-service-health"), dash_link("Infra Optimal", "jammy-infra-optimal"),
           dash_link("Workload Detail", DETAIL_UID), dash_link("DR·HA", "jammy-dr-ha")]
    write("01. Overview/service-health.json", service_health(), variables=[site_var()], links=nav)
    write("04. Infrastructure/infra-optimal.json", infra_optimal(),
          variables=[site_var(), query_var("service", "서비스", f'label_values(kube_pod_container_info{{{JS},container!="migrate"}}, container)')], links=nav)
    write("03. By Server & Service/workload-detail.json", workload_detail(),
          meta=new_meta(DETAIL_UID, "03-4. Workload Detail (워크로드 상세)",
                        "노드·서비스·Pod 단위 상세: 노드 요약, Pod 표, Pod별 CPU·메모리·throttling, 앱 지표. 오버뷰 칸을 누르면 여기로 온다.",
                        ["jammy", "detail", "workload"]),
          variables=[site_var(), query_var("node", "노드", f'label_values(kube_pod_info{{{JS},site=~"$site"}}, node)'),
                     query_var("service", "서비스", f'label_values(kube_pod_container_info{{{JS},site=~"$site",container!="migrate"}}, container)'),
                     query_var("pod", "Pod", f'label_values(kube_pod_info{{{JS},site=~"$site",node=~"$node"}}, pod)', hide=2)],
          links=nav)
    write("01. Overview/dr-ha.json", dr_ha(),
          meta=new_meta("jammy-dr-ha", "01-3. DR·HA 상태",
                        "어느 사이트가 활성인지, Standby(Site B)가 인계 준비됐는지, 지금 잃을 수 있는 데이터(RPO)는 얼마인지 한 화면에서 본다.",
                        ["jammy", "overview", "dr", "ha"]),
          variables=[dict(site_var(), hide=2)], links=nav)
