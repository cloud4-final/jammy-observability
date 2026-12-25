"""Operator preview of recovery coverage and verified progress."""

from datetime import datetime, timedelta, timezone
import json
from math import isfinite
from html import escape
import re
from urllib.parse import urlencode

from incident_questions import CHAT_STYLES, question_panel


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
ARCHIVE_ID = re.compile(r"[0-9a-f]{32}")
STATUS_ICONS = {
    "confirmed": "✓", "fault": "×", "not_met": "×",
    "in_progress": "…", "unverified": "?", "not_required": "–",
}
SERVICE_ICONS = {
    "DynamoDB lease": ("AWS", "aws"),
    "명령 라우터": ("λ", "aws"),
    "SQS FIFO": ("≡", "aws"),
    "S3 포털 사본": ("S3", "storage"),
    "AWS 보관": ("S3", "storage"),
    "Garage A": ("S3", "storage"),
    "JetStream A": ("JS", "queue"),
    "JetStream B": ("JS", "queue"),
    "db-main": ("PG", "database"),
    "db-b2": ("PG", "database"),
    "B1 정산": ("AF", "database"),
}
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


def read_history(directory, max_bytes):
    try:
        paths = sorted(
            (path for path in directory.glob("*.json") if ARCHIVE_ID.fullmatch(path.stem)),
            key=lambda path: path.stat().st_mtime, reverse=True,
        )
    except OSError:
        return {}
    history = {}
    for path in paths[:25]:
        try:
            if path.is_symlink():
                continue
            report = read_progress(path, max_bytes)
            if report["steps"] and isinstance(report.get("trial"), str):
                history[path.stem] = report
        except (OSError, TypeError, ValueError):
            continue
    return history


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
    def confirmed(key):
        return steps.get(key, {}).get("state") == "confirmed"

    def tile(x, y, title, detail, key=None, visual=""):
        state = steps.get(key, {}).get("state") if key else None
        if state in STATES:
            detail = STATES[state] if state != "confirmed" else detail
        tone = ("confirmed" if state == "confirmed" else state or "") if not visual else visual
        icon, category = SERVICE_ICONS.get(title, ("•", "service"))
        marker = STATUS_ICONS.get(tone)
        marker_html = (f'<text class="node-state" x="{x + 127}" y="{y + 16}">{marker}</text>'
                       if marker else "")
        content = (f'<rect x="{x}" y="{y}" width="140" height="53" rx="9"/>'
                   f'<rect class="service-badge {category}" x="{x + 8}" y="{y + 10}" width="23" height="16" rx="4"/>'
                   f'<text class="badge-label" x="{x + 19.5}" y="{y + 22}">{icon}</text>'
                   f'<text class="node-title" x="{x + 37}" y="{y + 22}">{title}</text>'
                   f'<text class="node-note" x="{x + 10}" y="{y + 41}">{detail}</text>' + marker_html)
        if key in steps:
            return f'<a class="node {tone}" href="#step-{key}" aria-label="{title} · {detail}">{content}</a>'
        return f'<g class="node {tone}">{content}</g>'

    def area(x, y, width, height, title, tone=""):
        return (f'<rect class="zone {tone}" x="{x}" y="{y}" width="{width}" height="{height}" rx="16"/>'
                f'<text class="zone-label" x="{x + 16}" y="{y + 25}">{title}</text>')

    a_interrupted = "fault takeover-fault" if confirmed("a_metering_interrupted") else ""
    b_chain = "verified-flow" if confirmed("b_metering_during_a_outage") else "standby-flow"
    a_return = "verified-flow" if confirmed("first_restored_a_device_ack") else "standby-flow"
    a_path = "fault-flow" if a_interrupted else "base-flow"
    areas = (
        area(10, 25, 172, 550, "현장 · 외부", "field-zone"),
        area(201, 25, 812, 231, "거점 A · 계량·지시", "site-a-zone"),
        area(201, 340, 812, 235, "거점 B · 인수·대기", "site-b-zone"),
        area(1030, 25, 172, 550, "AWS", "aws-zone"),
    )
    wires = (
        (a_path + " a-intake", "M166 180 H194 V88 H217"),
        ("base-flow", "M357 88H377 M517 88H537 M677 88H697 M837 88H857"),
        ("base-flow", "M607 114V145 M677 171H697 M767 198V274H607"),
        ("control-flow", "M1046 161H1002V230H517 M377 227H357 M217 225H192V180H166"),
        ("control-flow", "M1116 188V219 M1116 272V300H985V426H997"),
        ("replica-flow", "M997 88H1005V405H997"),
        ("base-flow", "M997 171H1017V337H1046"),
        ("base-flow", "M1046 525H1022V308H677"),
        (b_chain + " b-takeover", "M166 180H190V405H217 M357 405H377 M517 405H537 M677 405H697 M837 405H857"),
        (b_chain + " b-takeover", "M607 432V455 M677 482H697"),
        ("command-flow", "M377 541H357 M217 541H192V185H166 M1116 272V318H980V542H517"),
        ("base-flow a-failback", "M166 180H194V88H217"),
        (a_return + " a-failback", "M217 225H192V180H166"),
    )
    paths = "".join(f'<path class="wire {style}" d="{points}"/>' for style, points in wires)
    interruption = ('<g class="break-mark takeover-fault" aria-label="A 계량 경로 중단">'
                    '<title>A 계량 경로 중단</title><circle cx="194" cy="139" r="9"/>'
                    '<path d="M190 135l8 8m0-8-8 8"/></g>' if a_interrupted else "")
    nodes = (
        tile(26, 75, "plantsim", "시험 계량 송신"),
        tile(26, 154, "VPP 설비", "태양광 · ESS · 데이터센터"),
        tile(26, 439, "설비 ACK", "A 복귀 뒤 확인", "first_restored_a_device_ack"),
        tile(217, 62, "VIP · keepalived", "A 수신 주소"),
        tile(377, 62, "ingest-a", "A 수신 중단" if a_interrupted else "A 계량 수신",
             "a_metering_interrupted", a_interrupted),
        tile(537, 62, "JetStream A", "raw-a1 · raw-a2"),
        tile(697, 62, "processor-a", "분 단위 집계"),
        tile(857, 62, "db-main", "A 주 DB 복귀", "a_db_primary"),
        tile(537, 145, "archiver-a", "시간 단위 봉인"),
        tile(697, 145, "Garage A", "Parquet 원본"),
        tile(857, 145, "포털 게시자", "사업자 계량·정산"),
        tile(217, 200, "dispatcher-a", "설비 지시 발송"),
        tile(377, 200, "instruction-api", "감축 지시 접수"),
        tile(537, 273, "B1 정산", "정산·재실행 대조", "b1_settlement_readback"),
        tile(217, 379, "수신 입구 B", "B 대체 주소"),
        tile(377, 379, "ingest-b", "B 첫 저장", "b_metering_during_a_outage"),
        tile(537, 379, "JetStream B", "raw-b"),
        tile(697, 379, "processor-b", "B 분 단위 집계"),
        tile(857, 379, "db-b2", "B 주 DB 확인", "b_db_primary"),
        tile(537, 455, "archiver-b", "B 원본 봉인"),
        tile(697, 455, "AWS 보관", "B Parquet 원본"),
        tile(857, 455, "재주입 실행기", "누락 확인", "b_to_a_replay"),
        tile(217, 511, "dispatcher-b", "B 신규 지시 ACK", "new_b_commands"),
        tile(377, 511, "instruction-api-b", "B 감축 지시 접수"),
        tile(1046, 62, "DynamoDB lease", "B 인수 기록", "b_lease_acquired"),
        tile(1046, 135, "명령 라우터", "지시 분기"),
        tile(1046, 219, "SQS FIFO", "지시 보존", "queued_sqs_recovery"),
        tile(1046, 310, "S3 포털 사본", "계량·정산 게시"),
        tile(1046, 499, "관측 허브", "로그 · 경보 · 지표"),
    )
    mobile_flows = (
        (a_path, "A 계량과 보관",
         "현장 설비 → VIP → ingest-a → JetStream A → processor-a → db-main",
         "JetStream A → archiver-a → Garage A → B1 정산", "a_metering_interrupted"),
        (b_chain, "B2 계량과 보관",
         "현장 설비 → B 수신 입구 → ingest-b → JetStream B → processor-b → db-b2",
         "JetStream B → archiver-b → AWS 원본 보관", "b_metering_during_a_outage"),
        ("control-flow", "감축 지시와 설비 ACK",
         "AWS 명령 라우터 → 활성 거점 instruction-api → dispatcher → 현장 설비",
         "전달 대기 지시는 SQS FIFO에 보관", None),
        ("replica-flow", "거점 간 복제와 복귀",
         "db-main → db-b2 복제",
         "B 보관 계량 → 재주입 실행기 → A 복귀 뒤 대조", "b_to_a_replay"),
    )
    mobile_cards = []
    for style, title, path, branch, key in mobile_flows:
        step = steps.get(key)
        evidence = (
            f'<a class="evidence" href="#step-{key}">단계 근거 · {STATES[step["state"]]}</a>'
            if step else ""
        )
        mobile_cards.append(
            f'<li class="{style}"><h3>{title}</h3><p>{path}</p><p>{branch}</p>{evidence}</li>'
        )
    return (
        '<div class="arch-diagram">'
        '<svg class="topology" viewBox="0 0 1212 588" role="group" '
        'aria-label="현장, 거점 A, 거점 B, B1 정산과 AWS의 계량과 제어 경로">'
        + "".join(areas) + paths + interruption + "".join(nodes) + '</svg></div>'
        '<div class="legend"><span class="base-flow">계량·저장</span><span class="control-flow">지시·보관</span>'
        '<span class="replica-flow">DB 복제</span><span class="fault-flow">수신 중단 기록</span>'
        '<span class="verified-flow">확인된 전환 경로</span><span class="standby-flow">대기 경로</span></div>'
        '<ul class="arch-flows" aria-label="데이터 흐름">' + "".join(mobile_cards) + '</ul>'
    )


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


def incident_choices(incidents):
    return [
        (item["id"], str(item.get("alertname") or "경보"))
        for item in incidents
        if isinstance(item.get("id"), str) and re.fullmatch(r"[0-9a-f]{24}", item["id"])
    ]


def investigation_section(incidents, grafana_url):
    rows = []
    for item in incidents:
        identifier = item.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{24}", identifier):
            continue
        label = "근거 확인" if item.get("status") == "explained" else "판단 보류"
        name = escape(str(item.get("alertname") or "경보"))
        rows.append(
            f'<li><div><a href="/ops/incidents/{identifier}/explain">{name}</a>'
            f'<span>{label} · {step_time(item.get("starts_at")) or "발생 시각 미확인"}</span></div>'
            f'<a class="evidence" href="/ops/incidents/{identifier}/explain#incident-questions" '
            f'data-chat-incident="{identifier}" '
            f'aria-label="{name} 사건 채팅 열기">채팅 열기</a></li>'
        )
    entries = "<ul>" + "".join(rows) + "</ul>" if rows else "<p>표시할 조사 기록이 없습니다.</p>"
    links = (dashboard(grafana_url, "jammy-obs-hub", "로그·수집기 상태")
             + dashboard(grafana_url, "jammy-dr-ha", "DR·HA 지표"))
    return ('<section class="card" id="investigation"><h2>사건과 원인 설명</h2>'
            '<p>경보별 판단과 근거는 사건 기록에서 확인합니다.</p>'
            f'{entries}<div class="evidence-links">{links}</div></section>')


def summary_cards(data, steps, live, stale):
    def phase_value(takeover, restored):
        return (f'<span data-flow-value="takeover">{takeover}</span>'
                f'<span data-flow-value="return">{restored}</span>')

    def ack_time(key):
        step = steps.get(key, {})
        observed = aware_time(step.get("at")) if step.get("state") == "confirmed" else None
        return observed.astimezone(KST).strftime("%H:%M:%S") if observed else "미확인"

    signals = data.get("signals")
    signals = signals if isinstance(signals, dict) and live and not stale else {}
    lease = signals.get("lease_active")
    lease_text = escape(str(lease)) if isinstance(lease, str) and lease else "미확인"
    b_ack = ack_time("new_b_commands")
    a_ack = ack_time("first_restored_a_device_ack")
    last_ack = a_ack if a_ack != "미확인" else b_ack
    if data and not live:
        b_confirmed = steps.get("b_lease_acquired", {}).get("state") == "confirmed"
        a_confirmed = steps.get("a_db_primary", {}).get("state") == "confirmed"
        lease_text = phase_value("B 인수 확인" if b_confirmed else "미확인",
                                 "A 복귀 확인" if a_confirmed else "미확인")
        last_ack = phase_value(b_ack, a_ack)
    pending = signals.get("raw_b_pending")
    complete = sum(item["state"] == "confirmed" for item in steps.values())
    cards = (
        ("운영 거점", lease_text, "회차 기준" if data and not live else "lease 관측", "site"),
        ("설비 ACK", last_ack, "증거 시각 · KST", "ack"),
        ("B 계량 대기", f"{pending:,}건" if type(pending) is int and pending >= 0 else "미확인",
         "JetStream raw-b", "queue"),
        ("복구 검증", f"{complete} / {len(steps)}" if steps else "기록 대기",
         "확인된 단계" if steps else "복구 진행 자료", "progress"),
    )
    return '<div class="metrics">' + "".join(
        f'<section class="metric {kind}"><span>{label}</span><strong>{value}</strong><small>{caption}</small></section>'
        for label, value, caption, kind in cards
    ) + '</div>'


def history_section(history, selected, *, preview=False):
    rows = []
    for key, entry in history.items():
        verified = sum(step["state"] == "confirmed" for step in entry["steps"])
        source = "보존 리허설" if entry["mode"] == "recorded_rehearsal" else "운영 회차"
        title = escape(entry["trial"])
        if not preview:
            current = ' aria-current="true"' if key == selected else ""
            title = f'<a href="/ops/recovery?run={key}#timeline"{current}>{title}</a>'
        rows.append(f'<tr><td>{title}</td><td>{source}</td>'
                    f'<td>{step_time(entry.get("observed_at_utc")) or "—"}</td>'
                    f'<td>{verified} / {len(entry["steps"])}단계 확인</td></tr>')
    contents = ('<div class="table-scroll"><table><thead><tr><th scope="col">회차</th>'
                '<th scope="col">출처</th><th scope="col">마지막 관측</th><th scope="col">기록</th></tr>'
                f'</thead><tbody>{"".join(rows)}</tbody></table></div>'
                if rows else '<p>보존된 회차가 없습니다.</p>')
    return '<section class="card" id="recovery-history"><h2>복구 기록</h2>' + contents + '</section>'


def recovery_page(report, unreadable=False, *, now=None, grafana_url=None, incidents=(), preview=False,
                  history=None, selected=None):
    data = report or {}
    live = data.get("mode") == "live" and selected is None
    stale = live and (data.get("snapshot_stale") or is_stale(data, now or datetime.now(timezone.utc)))
    steps = {item["step"]: item for item in data.get("steps", [])}
    entries = list(steps.values())
    verified = [item for item in entries if item["state"] == "confirmed"]
    last = max((item for item in verified if aware_time(item.get("at"))),
               key=lambda item: aware_time(item.get("at")), default=None)
    subtitle = "마지막 기록" if stale else f"확인 {len(verified)} / {len(entries)}단계"
    skipped = sum(item["state"] == "not_required" for item in entries)
    if skipped and not stale:
        subtitle += f" · 대상 없음 {skipped}단계"
    if last:
        subtitle += " · " + str(last.get("title") or last["step"])
    events = []
    direction_keys = {"a_db_primary", "a_return_approved", "first_restored_a_device_ack",
                      "b_to_a_replay", "b1_settlement_readback"}
    for item in sorted(entries, key=lambda entry: (aware_time(entry.get("at")) is None,
                                                     aware_time(entry.get("at")))):
        key = item["step"]
        title = escape(str(item.get("title") or key))
        direction = "return" if key in direction_keys else "takeover"
        events.append(
            f'<li id="step-{escape(key, quote=True)}" data-direction="{direction}">'
            f'{step_time(item.get("at")) or "<time>—</time>"}<strong>{title}</strong>'
            f'<span class="step-state {item["state"]}">{STATES[item["state"]]}</span>'
            f'{stage_evidence(item, grafana_url)}</li>'
        )
    timeline = ('<section class="card" id="timeline"><div class="section-heading"><h2>복구 이벤트</h2>'
                f'<span>{escape(subtitle)}</span></div><ol class="event-list">{"".join(events)}</ol></section>'
                if events else '<section class="card" id="timeline"><h2>복구 이벤트</h2><p>기록 대기</p></section>')
    cards = []
    for index, (name, keys, runbook) in enumerate(CASES, 1):
        states = [STATES[steps[key]["state"]] for key in keys if key in steps]
        evidence = " · ".join(states) if states else "실행 증거 대기"
        cards.append(f'<details class="scenario" id="case-{index}"><summary>{name}<span>{evidence}</span>'
                     f'</summary><p>{runbook}</p></details>')

    kind = ("갱신 지연 · 현재 상태 미확인" if stale else "라이브 스냅샷" if live
            else "보존 운영 회차" if selected and data.get("mode") == "live"
            else "보존 리허설" if report else "기록 대기")
    banner = "진행 기록을 읽을 수 없습니다" if unreadable else kind
    trial = escape(str(data.get("trial") or ""))
    observed = step_time(data.get("observed_at_utc"))
    duration_values = data.get("durations_s")
    durations = []
    if isinstance(duration_values, dict) and not stale:
        for key, label in DURATIONS.items():
            seconds = duration_values.get(key)
            if type(seconds) in (int, float) and 0 <= seconds <= 86400 and isfinite(seconds):
                durations.append(f'<li>{label}<b>{seconds:.1f}초</b></li>')
    timing_hidden = "" if durations else " hidden"
    timing = (f'<section class="card timing" id="timing"{timing_hidden}><h2>복구 시간</h2>'
              f'<ul>{"".join(durations)}</ul></section>')
    refresh = ' data-refresh-live' if live and not preview else ""
    home = "#top" if preview else "/ops/recovery"
    mode = "recorded" if report and not live else "pending" if stale or not report else "live"
    notice = ("이 회차에 저장된 증거로 경로를 표시합니다." if mode == "recorded" else
              "확인된 단계의 신호만 구성도에 표시합니다." if mode == "live" else
              "현재 운영 상태를 판정할 수 있는 기록을 기다립니다.")
    preview_note = '<span class="preview-tag">화면 미리보기</span>' if preview else ""
    current_steps = {} if stale else steps
    topology = dependency_map(current_steps)
    choices = incident_choices(incidents)
    inline_chat = question_panel(choices[0][0] if choices else "", choices=choices) if live and not preview else ""
    chat_nav = '<a href="#incident-questions">장애 근거 채팅</a>' if inline_chat else ""
    operator_nav = (
        '<a href="http://127.0.0.1:18081/">운영자 콘솔 홈</a>'
        '<a href="http://127.0.0.1:18081/#/plants">설비 현황</a>'
        if not preview else ""
    )
    return (
        '<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width,initial-scale=1">' +
        '<title>재해복구 센터 · JAMMY 운영자 콘솔</title><style>' + STYLES
        + (CHAT_STYLES if inline_chat else "") + '</style></head>'
        f'<body data-flow="takeover"{refresh}><div class="layout"><aside class="sidebar">'
        f'<a class="brand" href="{home}"><i>↗</i> JAMMY 운영자 콘솔</a>'
        '<nav aria-label="복구 탐색"><span class="nav-label">장애 대응</span>'
        f'<a class="current" href="{home}" aria-current="page"><span aria-hidden="true">◈</span>재해복구 센터</a>'
        '<a href="#architecture"><span aria-hidden="true">▦</span>아키텍처</a>'
        '<a href="#timeline"><span aria-hidden="true">↳</span>복구 이벤트</a>'
        '<a href="#investigation"><span aria-hidden="true">◇</span>장애 설명</a>'
        '<a href="#recovery-history"><span aria-hidden="true">▤</span>복구 기록</a>'
        + chat_nav + operator_nav + '</nav></aside><div class="work">'
        '<header class="top" id="top"><span>운영자 콘솔 <b>/ 재해복구 센터</b></span>'
        f'<div>{preview_note}<span class="pill {mode}">{banner}</span>'
        '<span id="refresh-error" class="pill pending" role="status" hidden>갱신 지연 · 마지막 표시 기록</span>'
        '</div></header>'
        '<main><section class="workspace-heading"><div><h1>재해복구 센터</h1>'
        '<p>계량과 지시가 끊긴 구간을 보고, 인수·복귀 단계의 근거를 확인합니다.</p></div>'
        '<div class="switch" aria-label="복구 흐름"><button type="button" aria-pressed="true" data-flow="takeover">'
        '거점 인수 A → B</button><button type="button" aria-pressed="false" data-flow="return">'
        '거점 복귀 B → A</button><a href="#recovery-history">복구 기록</a></div></section>'
        + summary_cards(data, steps, live, stale) +
        '<div class="recovery-board">'
        '<section class="card architecture" id="architecture"><div class="section-heading">'
        '<h2>아키텍처 · 데이터 흐름</h2><span>계량 → 저장 · 감축 지시 → 설비 ACK</span></div>'
        + phase_navigation(current_steps) +
        f'<div class="notice {mode}"><strong>{banner}</strong><span>{notice}</span>'
        f'<span class="provenance"><code>{trial}</code>{observed}</span></div>'
        + topology + '</section>' + inline_chat + '</div><div class="inspection">'
        + timeline + '<div class="details-column">' + investigation_section(incidents, grafana_url) + timing
        + '<section class="card operator" id="approval"><h2>운영자 승인</h2><p>사전 점검 결과를 확인한 뒤 지정된 실행기에서 승인합니다.</p>'
        '<details class="operator-note"><summary>승인 절차 보기</summary>'
        '<p>A → B 인수는 A 쓰기 차단, B 복제 상태와 진행 중인 배포를 확인합니다. '
        'B → A 복귀는 A 복제 상태, 대기 계량과 설비 응답을 확인합니다.</p>'
        '<p>점검이 끝나면 실행 담당자가 운영 실행기에서 회차를 열고 승인합니다. '
        '승인·인수·복귀 여부는 실행기의 기록으로 확인합니다.</p></details>'
        '<div class="evidence-links"><a class="evidence" href="#timeline">복구 단계 보기</a></div></section>'
        + '</div></div>' + history_section(history or {}, selected, preview=preview)
        + '<section class="card" id="scenarios"><div class="section-heading"><h2>복구 시나리오</h2>'
        '<span>시나리오별 확인 내역</span></div><div class="case-grid">' + "".join(cards) + '</div></section>'
        + '</main></div></div><script>' + INTERACTION
        + (LIVE_REFRESH if refresh else "") + '</script></body></html>'
    )


INTERACTION = """
const modes = [...document.querySelectorAll(".switch button[data-flow]")];
function setMode(mode) {
  document.body.dataset.flow = mode;
  modes.forEach(button => button.setAttribute("aria-pressed", String(button.dataset.flow === mode)));
}
function restoreMode() {
  setMode(location.hash === "#return" ? "return" : "takeover");
}
for (const button of modes) {
  button.addEventListener("click", () => {
    setMode(button.dataset.flow);
    history.replaceState(null, "", "#" + button.dataset.flow);
  });
}
restoreMode();
"""


LIVE_REFRESH = """
const liveSections = [".top .pill", ".metrics", "#architecture", "#timeline",
  "#investigation", "#timing", "#recovery-history"];
const refreshError = document.getElementById("refresh-error");
async function refreshRecovery() {
  try {
    const response = await fetch(location.pathname + location.search, {
      cache: "no-store", signal: AbortSignal.timeout(8000),
    });
    if (!response.ok) throw new Error("Recovery snapshot unavailable");
    const snapshot = new DOMParser().parseFromString(await response.text(), "text/html");
    if (!snapshot.querySelector("#architecture")) throw new Error("Invalid recovery snapshot");
    for (const selector of liveSections) {
      const current = document.querySelector(selector);
      const update = snapshot.querySelector(selector);
      if (current && update && current.outerHTML !== update.outerHTML
          && !current.contains(document.activeElement)) {
        current.replaceWith(update);
      }
    }
    for (const scenario of document.querySelectorAll(".scenario")) {
      const status = snapshot.getElementById(scenario.id)?.querySelector("summary span");
      const current = scenario.querySelector("summary span");
      if (status && current.textContent !== status.textContent) current.textContent = status.textContent;
    }
    const picker = document.querySelector("[data-chat-select]");
    const nextPicker = snapshot.querySelector("[data-chat-select]");
    if (picker && nextPicker && !picker.disabled && picker !== document.activeElement
        && picker.innerHTML !== nextPicker.innerHTML) {
      const current = picker.selectedOptions[0];
      if (current?.value && ![...nextPicker.options].some(option => option.value === current.value)) {
        nextPicker.prepend(current.cloneNode(true));
      }
      if (picker.innerHTML !== nextPicker.innerHTML) {
        picker.replaceChildren(...nextPicker.options);
        if (current?.value) picker.value = current.value;
        picker.dispatchEvent(new Event("change"));
      }
    }
    refreshError.hidden = true;
  } catch {
    refreshError.hidden = false;
  } finally {
    setTimeout(refreshRecovery, 10000);
  }
}
setTimeout(refreshRecovery, 10000);
"""


STYLES = """
:root{color-scheme:light;--bg:#f2f5f9;--card:#fff;--aside:#102448;--ink:#15233c;--sub:#536379;
--line:#dce4ed;--blue:#225dcd;--blue-bg:#eaf1ff;--ok:#107654;--ok-bg:#e5f4ed;
--bad:#b92f2a;--bad-bg:#fff0ef;--amber:#92520c;--amber-bg:#fff2dd;--shadow:0 2px 5px #182a4610,0 9px 25px #182a4609}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 "IBM Plex Sans KR","Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;word-break:keep-all}
a{color:var(--blue)}a:focus-visible,button:focus-visible,[tabindex]:focus-visible,summary:focus-visible{outline:2px solid var(--blue);outline-offset:3px}
.layout{display:grid;grid-template-columns:202px minmax(0,1fr);min-height:100vh}
.sidebar{position:sticky;top:0;align-self:start;min-height:100vh;background:var(--aside);padding:20px 12px;color:#dce7fa}
.brand{display:flex;align-items:center;gap:9px;color:#fff;text-decoration:none;font-weight:750;padding:0 5px 29px;white-space:nowrap}
.brand i{display:grid;place-items:center;width:29px;height:29px;border-radius:8px;background:#2464df;font-size:22px;font-style:normal;line-height:1}
.sidebar nav{display:grid;gap:5px}
.nav-label{margin:4px 10px;color:#9eb1d0;font-size:.8rem}
.sidebar nav a{display:flex;align-items:center;gap:10px;min-height:40px;border-radius:9px;padding:7px 10px;color:inherit;text-decoration:none}
.sidebar nav a span{width:16px;text-align:center;font-size:17px}
.sidebar nav a:hover{background:#ffffff14}.sidebar nav .current{background:#265dc6;color:#fff;font-weight:700}
.work{min-width:0}.top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;min-height:58px;padding:8px clamp(16px,2vw,30px);border-bottom:1px solid var(--line);background:#fff;color:var(--sub);font-size:.87rem}
.top b{color:var(--ink)}.top>div{display:flex;gap:7px;align-items:center;flex-wrap:wrap}
.pill,.preview-tag{border-radius:999px;border:1px solid var(--line);background:#fff;padding:5px 10px;font-weight:650;white-space:nowrap}
.pill.recorded{background:var(--blue-bg);color:var(--blue);border-color:#d2e0fa}
.pill.live{background:var(--ok-bg);color:var(--ok);border-color:#c5e3d6}
.pill.pending{background:var(--amber-bg);color:var(--amber);border-color:#f2dbaf}
main{max-width:1810px;margin:auto;padding:clamp(16px,2vw,30px) clamp(14px,2vw,30px) 45px}
h1,h2,p{margin:0}h1{font-size:clamp(1.6rem,2.8vw,2.1rem);letter-spacing:-.045em;line-height:1.2}
h2{font-size:1.03rem;letter-spacing:-.025em}h2+p{margin:6px 0 0;color:var(--sub)}
.workspace-heading,.section-heading{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.workspace-heading{margin:0 0 16px}.workspace-heading p{color:var(--sub);margin-top:5px}
.switch{display:flex;align-items:center;flex-wrap:wrap;gap:3px;border-radius:11px;background:#e8edf5;padding:4px}
.switch button,.switch a{border:0;border-radius:8px;background:transparent;color:#455774;font-weight:675;font-size:.86rem;padding:8px 10px;text-decoration:none;cursor:pointer}
.switch button[aria-pressed=true]{background:white;box-shadow:0 2px 7px #14274118;color:var(--ink)}
.switch button:hover,.switch a:hover{color:var(--blue)}
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr));gap:12px;margin-bottom:13px}
.metric,.card{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow)}
.metric{display:grid;align-content:start;gap:3px;padding:15px 16px;min-height:101px}
.metric span,.metric small{color:var(--sub);font-size:.8rem}
.metric strong{font-size:clamp(1.25rem,2.15vw,1.8rem);line-height:1.2;letter-spacing:-.04em;font-variant-numeric:tabular-nums}
.metric strong span{font:inherit;color:inherit}
body[data-flow=takeover] [data-flow-value=return],body[data-flow=return] [data-flow-value=takeover]{display:none}
.metric.site strong{color:var(--blue)}.metric.progress strong{color:var(--ok)}
.card{padding:16px;margin:0;scroll-margin-top:12px;min-width:0}
.section-heading{margin-bottom:11px}.section-heading>span{color:var(--sub);font-size:.8rem}
.phases{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));margin:0 0 10px;gap:6px}
.phase{min-width:0;display:grid;gap:1px;padding:8px 10px;background:#eff3f8;color:var(--ink);text-decoration:none;border-radius:8px;border:1px solid transparent}
.phase small{display:none}.phase strong{font-size:.83rem}
.phase span{color:var(--sub);font-size:.75rem}.phase:hover{border-color:#a1b9e9}
.phase.confirmed,.step-state.confirmed{background:var(--ok-bg);color:var(--ok)}
.phase.confirmed span{color:inherit}.phase.in_progress,.step-state.in_progress{background:var(--blue-bg);color:var(--blue)}
.phase.not_met,.step-state.not_met{background:var(--bad-bg);color:var(--bad)}
.notice{display:flex;align-items:center;flex-wrap:wrap;gap:5px 10px;background:var(--blue-bg);border-left:4px solid var(--blue);padding:9px 12px;margin-bottom:10px;border-radius:8px;color:#20385d;font-size:.81rem}
.notice.pending{background:var(--amber-bg);border-color:#d49524;color:#664713}.notice.live{background:var(--ok-bg);border-color:var(--ok);color:#155940}
.provenance{margin-left:auto;display:inline-flex;gap:8px;align-items:center;flex-wrap:wrap}
.provenance time,.provenance code{font-size:.75rem;color:inherit}
.architecture{container-type:inline-size}
.recovery-board{display:grid;align-items:start;gap:12px}
.recovery-board .incident-chat{margin:0}
@media(min-width:1560px){.recovery-board:has(.incident-chat){grid-template-columns:minmax(0,1fr) minmax(310px,27%)}}
.arch-diagram{border:1px solid var(--line);border-radius:10px 10px 0 0;background:#f7f9fc}
.topology{width:100%;height:auto;display:block}
.arch-flows{display:none;list-style:none;padding:0;margin:0;gap:8px}
.arch-flows li{border:1px solid var(--line);border-inline-start:4px solid var(--wire);border-radius:8px;padding:10px 12px;background:#f7f9fc;overflow-wrap:anywhere}
.arch-flows h3{font-size:.95rem;margin:0 0 4px}
.arch-flows p{margin:4px 0;color:var(--sub)}
@container (max-width: 930px){.arch-diagram,.architecture .legend{display:none}.arch-flows{display:grid}}
.topology text{fill:var(--ink);font-size:13.4px;font-weight:690;font-family:inherit}
.topology .zone{fill:#fff;stroke:#d5deea;stroke-width:1.15}
.topology .site-a-zone{fill:#fffafa;stroke:#ebd6d7}.topology .site-b-zone{fill:#f5f9ff;stroke:#c7dbf5}
body[data-flow=return] .topology .site-a-zone{fill:#f3faf7;stroke:#c0e0d1}
.topology .zone-label{font-size:14px;font-weight:760}
.topology .field-zone{fill:#f2f7f4;stroke:#c6ddcd}.topology .aws-zone{fill:#fff6e9;stroke:#edd4ad}
.topology .node .service-badge{fill:#e9efff;stroke:none}.topology .node .service-badge.aws{fill:#ffebc9}
.topology .node .service-badge.storage{fill:#e3f1ee}.topology .node .service-badge.queue{fill:#eee8fb}
.topology .node .service-badge.database{fill:#e2edf8}
.topology .node .badge-label{font-size:9px;text-anchor:middle}
.topology .node-title{font-size:12px}.topology .node-state{font-size:11px;text-anchor:middle}
.topology .node.in_progress>rect:first-of-type{fill:var(--blue-bg);stroke:var(--blue)}
.topology .break-mark circle{fill:var(--bad-bg);stroke:var(--bad);stroke-width:1.5}
.topology .break-mark path{fill:none;stroke:var(--bad);stroke-width:2}
body[data-flow=return] .break-mark{display:none}
.topology .node>rect:first-of-type{fill:#fff;stroke:#a7bce1;stroke-width:1.4}
.topology .node circle{fill:#2862c7}.topology .node .node-note{font-size:11px;fill:#536379;font-weight:520}
.topology .node.confirmed>rect:first-of-type{fill:#e6f5ee;stroke:#36906b}.topology .node.confirmed circle{fill:var(--ok)}
.topology .node.confirmed .node-note{fill:var(--ok)}
.topology .node.unverified>rect:first-of-type,.topology .node.not_required>rect:first-of-type{stroke:#afbdcd;stroke-dasharray:4 3;fill:#f8fafc}
.topology .node.unverified circle,.topology .node.not_required circle{fill:#aeb9c8}
.topology .node.fault>rect:first-of-type,.topology .node.not_met>rect:first-of-type{fill:var(--bad-bg);stroke:#cd5c58}
.topology .node.fault circle,.topology .node.not_met circle{fill:#c93935}
.topology .node.fault .node-note,.topology .node.not_met .node-note{fill:var(--bad)}
.topology .node:focus>rect:first-of-type,.topology a.node:hover>rect:first-of-type{stroke-width:2.5}
.wire{fill:none;stroke-width:2.2;stroke-dasharray:5 4;stroke-linecap:round}
.base-flow{--wire:#326ed7}.control-flow,.command-flow{--wire:#c18431}.replica-flow,.standby-flow{--wire:#9aacbf}
.fault-flow{--wire:#cc4b42}.verified-flow{--wire:#27855e}.wire{stroke:var(--wire)}
.wire.standby-flow{opacity:.68}.wire.a-failback{display:none}
body[data-flow=return] .wire.a-failback{display:inline}body[data-flow=return] .wire.a-intake{display:none}
body[data-flow=return] .wire.b-takeover{opacity:.3}
body[data-flow=return] .node.takeover-fault>rect:first-of-type{fill:#fff;stroke:#a7bce1}
body[data-flow=return] .node.takeover-fault circle{fill:var(--blue)}
body[data-flow=return] .node.takeover-fault .node-note{fill:var(--sub)}
.legend{display:flex;flex-wrap:wrap;gap:5px 15px;padding:8px 11px;border:1px solid var(--line);border-top:0;border-radius:0 0 10px 10px;color:var(--sub);font-size:.73rem}
.legend span::before{content:"";display:inline-block;width:16px;border-top:2px dashed var(--wire);margin:0 5px 3px 0}
.inspection{margin:13px 0;display:grid;grid-template-columns:minmax(0,1.75fr) minmax(260px,1fr);align-items:start;gap:12px}
.details-column{display:grid;gap:11px}.event-list{padding:0;margin:0;list-style:none}
.event-list li{display:flex;align-items:center;gap:7px 9px;flex-wrap:wrap;border-bottom:1px solid #e8edf4;padding:9px 2px;scroll-margin:15px}
.event-list li:last-child{border:0}.event-list li:target{background:var(--blue-bg)}
.event-list time{color:var(--sub);font-size:.77rem;min-width:105px;font-variant-numeric:tabular-nums}
.event-list strong{font-size:.85rem}.event-list .evidence{margin-left:auto}
body[data-flow=return] [data-direction=takeover],body[data-flow=takeover] [data-direction=return]{opacity:.68}
.event-list li:target{opacity:1}
.step-state{border-radius:5px;padding:2px 6px;background:#edf1f6;color:var(--sub);font-size:.71rem;white-space:nowrap}
.evidence{display:inline-block;color:var(--blue);font-size:.82rem;font-weight:650}
.evidence-links{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0 0}.evidence-links .evidence{border-radius:6px;background:var(--blue-bg);padding:4px 7px;text-decoration:none}
#investigation ul{list-style:none;padding:0;margin:8px 0}
#investigation li{display:flex;justify-content:space-between;align-items:center;gap:6px 12px;flex-wrap:wrap;padding:9px 0;border-bottom:1px solid var(--line)}
#investigation li span{display:block;font-size:.8rem;color:var(--sub)}
.timing ul{padding:0;margin:5px 0 0;list-style:none}.timing li{display:flex;justify-content:space-between;gap:6px;padding:5px 0;color:var(--sub)}
.timing b{color:var(--ink);font-variant-numeric:tabular-nums;white-space:nowrap}
.operator-note{background:#eff3f8;border-radius:7px;padding:8px 9px;margin-top:8px;color:var(--sub);font-size:.81rem}
#recovery-history{margin-bottom:13px}
.table-scroll{overflow:auto}.table-scroll table{width:100%;border-collapse:collapse;text-align:left}
.table-scroll :is(th,td){padding:9px 10px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
.table-scroll th{color:var(--sub);font-size:.83rem}
.case-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px}
.scenario{border:1px solid var(--line);border-radius:9px;padding:8px 10px;scroll-margin:20px}
.scenario summary{cursor:pointer;font-weight:680;font-size:.86rem}.scenario summary span{margin-left:7px;color:var(--sub);font-weight:500;font-size:.75rem}
.scenario p{margin-top:6px;color:var(--sub);font-size:.82rem}
@media(max-width:1100px){.layout{grid-template-columns:165px minmax(0,1fr)}.brand{font-size:.84rem}.inspection{grid-template-columns:1fr}.details-column{grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr))}}
@media(max-width:760px){.layout{grid-template-columns:1fr}.sidebar{position:static;min-height:0;padding:9px 12px}.brand{padding:0 0 8px}.sidebar nav{display:flex;gap:2px;flex-wrap:wrap}.sidebar nav a{min-height:32px;font-size:.78rem;gap:4px;padding:3px 6px}.nav-label{display:none}
.metrics{gap:8px}.metric{min-height:76px;padding:10px}
.phases{grid-template-columns:repeat(auto-fit,minmax(87px,1fr))}.phase{padding:5px 7px}
.provenance{margin-left:0}.case-grid{grid-template-columns:1fr}.card{padding:11px}.top{font-size:.75rem}}
@media(max-width:430px){.table-scroll :is(th,td){padding:7px 4px;font-size:.77rem}}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
"""
