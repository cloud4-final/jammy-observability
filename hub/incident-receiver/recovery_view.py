"""Operator preview of recovery coverage and verified progress."""

from datetime import datetime, timedelta, timezone
import json
from math import isfinite
from html import escape
import re
from urllib.parse import urlencode


CASES = (
    ("A 상실 · B2 인수", ("queued_sqs_recovery", "new_b_commands", "b_metering_during_a_outage"),
     "A 쓰기 차단, B2 lease·DB 인수, 새 계량 저장과 신규 설비 ACK"),
    ("A 복귀", ("first_restored_a_device_ack",),
     "B 입구 종료·큐 비우기, WAL 일치, A 복귀 및 새 설비 ACK"),
    ("선정 배치 재주입", ("b_to_a_replay",),
     "원본과 A 영수증·Garage 비교, 같은 입력을 반복했을 때 추가 0"),
    ("B1 정산·Airflow 복원", ("b1_restore",),
     "승인된 복원 환경에서 DB·DAG·인증 확인, 실제 정산과 재실행 대조"),
    ("Garage·AWS 사본 전환", ("storage_failover",),
     "봉인·manifest·해시 일치 후 읽기 경로 전환, 최신 리포트 확인"),
    ("관측·알림 경로 복구", ("observability_restore",),
     "대체 경로의 로그와 지표, 시험 경보의 운영 콘솔·Slack 도착 확인"),
    ("D1 데이터 교환·학습 재개", ("d1_resume",),
     "마지막 검증 모델 유지, 대체 입력과 체크포인트를 확인하고 학습 재개"),
    ("AWS 학습 작업 복구", ("aws_training_resume",),
     "AWS 작업 실패 후 입력 버전·체크포인트를 대조하고 승인된 실행 경로에서 재개"),
)

STATES = {"confirmed": "확인", "not_met": "미충족", "in_progress": "진행 중",
          "unverified": "미확인", "not_required": "대상 없음"}
LIVE_MAX_AGE = timedelta(seconds=120)
KST = timezone(timedelta(hours=9))
DURATIONS = {"cut_to_b_lease": "A 차단부터 B 인수",
             "a_link_restore_to_promotion": "A 연결 복구부터 DB 승격"}
STEP_DASHBOARDS = {
    "a_metering_interrupted": ("jammy-service-health", "수신 트래픽·오류"),
    "b_lease_acquired": ("jammy-dr-ha", "lease·거점 전환"),
    "b_db_primary": ("jammy-postgres-deep", "DB 역할·WAL"),
    "b_metering_during_a_outage": ("jammy-operator-overview", "B 계량·저장"),
    "new_b_commands": ("jammy-service-detail", "B 지시·ACK 지표"),
    "a_db_primary": ("jammy-postgres-deep", "A DB 역할·WAL"),
    "first_restored_a_device_ack": ("jammy-service-detail", "A 지시·ACK 지표"),
    "b_to_a_replay": ("jammy-postgres", "DB·JetStream"),
    "b1_settlement_readback": ("jammy-operator-overview", "저장 상태"),
}
PHASES = (
    ("감지", ("a_metering_interrupted",)),
    ("사전 점검", ("preflight", "a_write_fenced")),
    ("승인", ("b_operator_approved", "a_return_approved")),
    ("전환·복귀", ("b_lease_acquired", "b_db_primary", "a_db_primary")),
    ("결과 검증", ("b_metering_during_a_outage", "new_b_commands", "first_restored_a_device_ack",
              "b_to_a_replay", "b1_settlement_readback")),
)
ARCHITECTURE = (
    ("현장·관측", 12, ("발전소·설비", "JAMMY 관측 허브", "D1 학습·분석")),
    ("AWS 제어", 244, ("엣지·명령 라우터", "거점 lease·SQS", "AWS S3 사본")),
    ("거점 A · 실시간 처리", 476, ("A ingest·JetStream", "db-main·dispatcher A", "Garage 원본·리포트")),
    ("거점 B · 인수·정산", 708, ("B ingest·raw-b", "db-b2·dispatcher B", "B1 Airflow·db-b1")),
)


def aware_time(value):
    if not isinstance(value, str):
        return None
    try:
        observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return observed if observed.tzinfo else None
    except ValueError:
        return None


def is_stale(report, now):
    observed = aware_time(report.get("observed_at_utc"))
    return observed is None or not timedelta(0) <= now - observed <= LIVE_MAX_AGE


def read_progress(path, max_bytes, *, now=None):
    with path.open("rb") as stream:
        payload = stream.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise ValueError("recovery snapshot exceeds the allowed size")
    data = json.loads(payload)
    if (not isinstance(data, dict) or data.get("mode") not in {"recorded_rehearsal", "live"}
            or not isinstance(data.get("steps"), list) or type(data.get("recovery_verified")) is not bool):
        raise ValueError("invalid recovery snapshot")
    seen = set()
    for step in data["steps"]:
        if (not isinstance(step, dict) or not isinstance(step.get("step"), str)
                or step["step"] in seen or step.get("state") not in STATES):
            raise ValueError("invalid recovery step")
        seen.add(step["step"])
    if data["mode"] == "live":
        data["snapshot_stale"] = is_stale(data, now or datetime.now(timezone.utc))
        if data["snapshot_stale"]:
            data["recovery_verified"] = False
    return data


def step_time(value):
    at = aware_time(value)
    return f"<time>{at.astimezone(KST):%m/%d %H:%M:%S KST}</time>" if at else ""


def dashboard(grafana_url, uid, label, start=None, end=None):
    if not grafana_url:
        return ""
    start, end = aware_time(start), aware_time(end)
    query = urlencode({"from": int(start.timestamp() * 1000), "to": int(end.timestamp() * 1000)}) if start and end else ""
    url = f"{grafana_url}/d/{uid}" + (f"?{query}" if query else "")
    return f'<a class="evidence" href="{escape(url, quote=True)}">{label}</a>'


def stage_evidence(item, grafana_url):
    step = item["step"]
    if step not in STEP_DASHBOARDS:
        return ""
    start = aware_time(item.get("at"))
    if start is None:
        return ""
    if item["state"] != "confirmed":
        return ""
    uid, label = STEP_DASHBOARDS[step]
    start, end = start - timedelta(minutes=3), start + timedelta(minutes=3)
    return dashboard(grafana_url, uid, label, start.isoformat(), end.isoformat())


def dependency_map(steps):
    highlights = {
        "a_metering_interrupted": ("fault", "A 계량 중단 기록"),
        "b_lease_acquired": ("confirmed", "B lease 인수"),
        "a_db_primary": ("confirmed", "A DB 승격"),
        "first_restored_a_device_ack": ("confirmed", "A 설비 ACK"),
        "b1_settlement_readback": ("confirmed", "첫 정산·재실행 대조"),
    }
    known = {key: value for key, value in highlights.items() if steps.get(key, {}).get("state") == "confirmed"}
    nodes = (("first_restored_a_device_ack", "", ""), ("", "b_lease_acquired", ""),
             ("a_metering_interrupted", "a_db_primary", ""), ("", "", "b1_settlement_readback"))
    zones = []
    for (label, x, names), keys in zip(ARCHITECTURE, nodes):
        zones.append(f'<rect class="zone" x="{x}" y="12" width="208" height="232" rx="14"/>'
                     f'<text class="zone-label" x="{x + 14}" y="37">{label}</text>')
        for index, (name, key) in enumerate(zip(names, keys)):
            y = 54 + index * 62
            state, observed = known.get(key, ("", ""))
            zones.append(f'<g class="node {state}"><rect x="{x + 12}" y="{y}" width="184" height="49" rx="8"/>'
                         f'<text x="{x + 24}" y="{y + 21}">{name}</text>'
                         f'<text class="node-note" x="{x + 24}" y="{y + 38}">{observed}</text></g>')
    return ('<section class="card architecture" id="architecture"><div class="section-heading">'
            '<h2>복구 아키텍처</h2><div class="legend"><span class="fault">중단 기록</span>'
            '<span class="confirmed">확인된 단계</span><span>기본 경로</span></div></div>'
            '<div class="arch-scroll" tabindex="0"><svg viewBox="0 0 928 256" role="img" '
            'aria-label="현장·AWS·거점 A·거점 B와 선택 회차의 복구 증거">'
            '<defs><marker id="flow-end" markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto">'
            '<path d="M0 0l6 3L0 6z"/></marker></defs>' + "".join(zones) +
            '<g class="wires" marker-end="url(#flow-end)"><path d="M208 79h22V49h246v30h12"/>'
            '<path d="M208 90h20v16h480V79h12"/><path d="M440 79h22v62h26"/>'
            '<path d="M672 141h48"/><path d="M812 165v12"/><path d="M488 203h-48"/>'
            '<path d="M488 215h-22v19H228v-30h-20"/></g>'
            '</svg></div></section>')


def phase_navigation(steps):
    segments = []
    for index, (label, keys) in enumerate(PHASES, 1):
        observed = [steps[key]["state"] for key in keys if key in steps]
        state = "근거 대기"
        color = ""
        if "not_met" in observed:
            state, color = "미충족", "not_met"
        elif "in_progress" in observed:
            state, color = "진행 중", "in_progress"
        elif observed and all(value in {"confirmed", "not_required"} for value in observed):
            state, color = "기록 확인", "confirmed"
        elif "confirmed" in observed:
            state = "일부 확인"
        target = next((f"#step-{key}" for key in keys if key in steps), "#timeline")
        segments.append(f'<a href="{target}" class="phase {color}"><small>{index:02d}</small>'
                        f'<strong>{label}</strong><span>{state}</span></a>')
    return '<nav class="phases" aria-label="장애복구 단계">' + "".join(segments) + '</nav>'


def investigation_section(incidents, grafana_url):
    rows = []
    for item in incidents:
        identifier = item.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{24}", identifier):
            continue
        label = "근거 확인" if item.get("status") == "explained" else "판단 보류"
        name = escape(str(item.get("alertname") or "경보"))
        rows.append(f'<li><a href="/incidents/{identifier}">{name}</a> · {label}'
                    f'{step_time(item.get("starts_at"))}</li>')
    entries = "<ul>" + "".join(rows) + "</ul>" if rows else "<p>표시할 조사 기록이 없습니다.</p>"
    links = (dashboard(grafana_url, "jammy-obs-hub", "로그·수집기 상태")
             + dashboard(grafana_url, "jammy-dr-ha", "DR·HA 지표"))
    return ('<section class="card" id="investigation"><h2>장애 설명과 관측</h2>'
            '<p>조사 기록은 사건 ID로 엽니다. 위 복구 회차와의 연결은 별도 근거로 확인합니다.</p>'
            f'{entries}<div class="evidence-links">{links}</div></section>')


def recovery_page(report, unreadable=False, *, now=None, grafana_url=None, incidents=()):
    data = report or {}
    live = data.get("mode") == "live"
    stale = live and (data.get("snapshot_stale") or is_stale(data, now or datetime.now(timezone.utc)))
    steps = {item["step"]: item for item in data.get("steps", [])}
    timeline = ""
    if steps:
        entries = list(steps.values())
        verified = [item for item in entries if item["state"] == "confirmed"]
        last = max((item for item in verified if item.get("at")), key=lambda item: str(item["at"]), default=None)
        summary = "마지막 기록" if stale else f"확인 {len(verified)} / {len(entries)}단계"
        skipped = sum(item["state"] == "not_required" for item in entries)
        if skipped and not stale:
            summary += f" · 대상 없음 {skipped}단계"
        if last:
            summary += " · " + str(last.get("title") or last["step"])
        entries_html = "".join(
            f'<li id="step-{escape(item["step"], quote=True)}"><strong>{escape(str(item.get("title") or item["step"]))}</strong>'
            f'<span class="step-state {item["state"]}">{STATES[item["state"]]}</span>'
            f'{step_time(item.get("at"))}{stage_evidence(item, grafana_url)}</li>' for item in entries
        )
        timeline = (f'<section class="card" id="timeline"><h2>거점 복구 단계</h2>'
                    f'<p>{escape(summary)}</p><ol>{entries_html}</ol></section>')
    rows = []
    for index, (name, keys, runbook) in enumerate(CASES, 1):
        present = [steps[key] for key in keys if key in steps]
        if present:
            evidence = ("<p>마지막 기록</p>" if stale else "") + "<ul>" + "".join(
                f"<li>{escape(str(item.get('title') or item['step']))} · {STATES[item['state']]}"
                f"{escape(' · ' + str(item['at'])) if item.get('at') else ''}</li>" for item in present
            ) + "</ul>"
        else:
            evidence = "<p>실행 증거 대기</p>"
        rows.append(f'<section class="card" id="case-{index}"><h2>{name}</h2><p>{runbook}</p>{evidence}</section>')
    kind = ("실시간 갱신 지연 · 현재 상태 미확인" if stale else
            "진행 중인 시험" if live else "보존 리허설" if report else "기록 대기")
    banner = "진행 기록을 읽을 수 없습니다." if unreadable else kind
    trial = escape(str(data.get("trial") or ""))
    observed = aware_time(data.get("observed_at_utc"))
    updated = f"<p>증거 기준 {observed.astimezone(KST).strftime('%Y-%m-%d %H:%M:%S KST')}</p>" if observed else ""
    duration_values = data.get("durations_s")
    durations = []
    if isinstance(duration_values, dict) and not stale:
        for key, label in DURATIONS.items():
            seconds = duration_values.get(key)
            if type(seconds) in (int, float) and 0 <= seconds <= 86400 and isfinite(seconds):
                durations.append(f"<li>{label} · {seconds:.1f}초</li>")
    timing = (f'<section class="card timing" id="timing"><h2>복구 시간</h2><ul>{"".join(durations)}</ul></section>'
              if durations else "")
    scenario_links = "".join(f'<a href="#case-{index}">{name}</a>'
                             for index, (name, _, _) in enumerate(CASES, 1))
    refresh = '<meta http-equiv="refresh" content="10">' if live else ""
    update_label = "화면 10초 갱신" if live else "보존 자료 조회"
    return ('<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1">' + refresh +
            '<title>JAMMY 운영자 복구 진행</title><style>' + STYLES + '</style>'
            '<div class="layout"><aside><a class="brand" href="/ops/recovery">'
            '<svg viewBox="0 0 26 26" aria-hidden="true"><rect x="1" y="1" width="24" height="24" rx="7" fill="#1f5fd1"/>'
            '<path d="M7 15l4-7 3 5 2-3 3 5" fill="none" stroke="#fff" stroke-width="2" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>JAMMY 운영자 콘솔</a>'
            '<nav aria-label="복구 탐색"><a class="current" href="/ops/recovery" aria-current="page">재해복구 센터</a>'
            '<a href="#architecture">복구 아키텍처</a><a href="#scenarios">복구 시나리오</a>'
            '<a href="#investigation">장애 설명과 관측</a>' + ('<a href="#timeline">복구 단계</a>' if timeline else '')
            + ('<a href="#timing">복구 시간</a>' if timing else '') + '</nav></aside><div>'
            '<header class="top">운영자 콘솔 › <b>재해복구 센터</b></header>'
            '<main><section class="workspace-heading"><div><h1>재해복구 센터</h1>'
            '<p>아키텍처에서 영향 구간을 확인하고, 복구 결과의 근거를 대조합니다.</p></div>'
            f'<div class="status"><strong>{banner}</strong><code>{trial}</code>'
            f'<span>{update_label}</span>{updated}</div></section>'
            f'<nav class="scenarios" id="scenarios" aria-label="복구 시나리오">{scenario_links}</nav>'
            + (phase_navigation(steps) if steps else "") + dependency_map(steps) + '<div class="inspection">'
            + timeline + '<div>' + timing + investigation_section(incidents, grafana_url) + '</div></div>'
            + '<div class="case-grid">' + "".join(rows) + '</div>'
            + '</main></div></div></html>')


STYLES = """
:root{color-scheme:dark;--bg:#101319;--card:#191f2a;--aside:#101d36;--ink:#eff3fa;--sub:#aab7ca;
--line:#303a4a;--blue:#86b0ff;--blue-bg:#1b3058;--ok:#8fe3ae;--ok-bg:#17332b;--bad:#ff9caf;--bad-bg:#391e2b}
*{box-sizing:border-box;min-width:0}html{scroll-behavior:smooth}
body{margin:0;color:var(--ink);background:var(--bg);font:15px/1.55 "IBM Plex Sans KR",system-ui,sans-serif;
word-break:keep-all;overflow-wrap:anywhere}
a{color:var(--blue)}a:focus-visible,[tabindex]:focus-visible{outline:2px solid var(--blue);outline-offset:3px}
.layout{display:grid;grid-template-columns:220px minmax(0,1fr);min-height:100vh}
aside{position:sticky;top:0;align-self:start;min-height:100vh;padding:23px 13px;background:var(--aside);
border-right:1px solid #24334b}
.brand{display:flex;align-items:center;gap:9px;padding:3px 7px 24px;color:var(--ink);font-weight:750;text-decoration:none}
.brand svg{width:26px;height:26px;flex:none}aside nav{display:grid;gap:6px}
aside nav a,.scenarios a{display:inline-flex;align-items:center;min-height:40px;padding:7px 11px;border-radius:8px;
color:var(--sub);text-decoration:none;font-weight:600}
aside nav a:hover,.scenarios a:hover{background:var(--blue-bg);color:var(--ink)}
aside .current{background:#245dc6;color:#fff}
.top{position:sticky;top:0;z-index:2;background:#161c28;border-bottom:1px solid var(--line);padding:19px 24px;
color:var(--sub);font-size:.87rem}.top b{color:var(--ink)}
main{max-width:1460px;margin:auto;padding:24px 24px 46px}
h1{font-size:clamp(1.55rem,2.35vw,2.12rem);letter-spacing:-.035em;margin:0}h2{font-size:1.03rem;margin:0}
p,ul{margin:6px 0;color:var(--sub)}
.workspace-heading,.section-heading{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.workspace-heading{margin:0 0 20px}.status{padding:9px 12px;border:1px solid #34456a;border-radius:11px;
background:#1b2845;color:var(--ink);font-size:.82rem}
.status code{margin:0 .55rem;color:var(--blue)}.status span,.status p{color:var(--sub);margin:2px 0 0}
.scenarios,.phases{display:flex;gap:7px;flex-wrap:wrap;margin:0 0 13px;scroll-margin-top:5rem}
.scenarios a,.card,.phase{background:var(--card);border:1px solid var(--line)}
.phases{display:grid;grid-template-columns:repeat(5,minmax(0,1fr))}
.phase{display:grid;grid-template-columns:auto 1fr;gap:1px 7px;align-items:baseline;padding:8px 10px;
border-radius:9px;color:var(--ink);text-decoration:none;font-size:.88rem}
.phase small{color:var(--blue);font-variant-numeric:tabular-nums}
.phase span{grid-column:2;color:var(--sub);font-size:.77rem}.phase:hover{border-color:var(--blue)}
.card{padding:15px 17px;margin:12px 0;border-radius:13px;scroll-margin-top:5rem}
.architecture{background:#141a24}.legend{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:.77rem;color:var(--sub)}
.legend span{border-left:3px solid #65748d;padding-left:5px;background:none}.legend .fault{border-color:var(--bad);color:var(--bad)}
.legend .confirmed{border-color:var(--ok);color:var(--ok)}
.arch-scroll{overflow-x:auto;margin:7px 0 0}.arch-scroll svg{display:block;width:100%;min-width:690px;min-height:220px}
.arch-scroll .zone{fill:#1b2331;stroke:#303b4e}.arch-scroll text{fill:var(--ink);font-family:system-ui,sans-serif;font-size:13px}
.arch-scroll .zone-label{fill:#a6b6cc;font-weight:700}.arch-scroll .node rect{fill:#171e2a;stroke:#475874}
.arch-scroll .node-note{fill:var(--sub);font-size:10.5px}.arch-scroll .fault rect{fill:var(--bad-bg);stroke:var(--bad);stroke-width:1.5}
.arch-scroll .fault .node-note{fill:var(--bad)}.arch-scroll .confirmed rect{fill:var(--ok-bg);stroke:#518a74}
.arch-scroll .confirmed .node-note{fill:var(--ok)}.arch-scroll .wires{fill:none;stroke:#8292ad;stroke-width:1.25}
.arch-scroll marker path{fill:#8292ad}
.inspection{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr);gap:14px;align-items:start}
.case-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,235px),1fr));gap:13px}
.case-grid .card{margin-top:0}.timing ul{display:grid;gap:6px}.timing li{font-variant-numeric:tabular-nums}
.evidence{display:inline-block;margin:.23rem .1rem .23rem .55rem;color:var(--blue);font-size:.84rem}
.evidence-links{display:flex;gap:5px;flex-wrap:wrap}
ol{padding-left:1.5rem;margin-bottom:0}ol li{padding:.48rem 0;border-bottom:1px solid var(--line)}
ol li:last-child{border-bottom:0}ol li{scroll-margin-top:5rem}time{font-size:.85rem;margin-left:.5rem;color:var(--sub)}
.step-state{display:inline-block;border-radius:999px;padding:.1rem .45rem;margin-left:.5rem;font-size:.8rem;background:#222c3c}
.confirmed{background:var(--ok-bg);color:var(--ok)}.in_progress{background:#3a2a10;color:#ffcd71}
.not_met{background:var(--bad-bg);color:var(--bad)}.not_required{color:var(--sub)}
@media(max-width:67rem){.layout{grid-template-columns:185px minmax(0,1fr)}.inspection{grid-template-columns:minmax(0,1fr)}}
@media(max-width:48rem){.layout{grid-template-columns:minmax(0,1fr)}aside{position:static;min-height:0;border:0;
border-bottom:1px solid var(--line);padding:12px}aside nav{display:flex;flex-wrap:wrap}.brand{padding:0 6px 10px}
main,.top{padding-left:14px;padding-right:14px}.phases{grid-template-columns:repeat(auto-fit,minmax(102px,1fr))}}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
"""
