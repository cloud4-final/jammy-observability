"""Operator preview of recovery coverage and verified progress."""

from datetime import datetime, timedelta, timezone
import json
from math import isfinite
from html import escape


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
          "unverified": "미확인"}
LIVE_MAX_AGE = timedelta(seconds=120)
KST = timezone(timedelta(hours=9))
DURATIONS = {"cut_to_b_lease": "A 차단부터 B 인수",
             "a_link_restore_to_promotion": "A 연결 복구부터 DB 승격"}


def observation_time(report):
    value = report.get("observed_at_utc")
    if not isinstance(value, str):
        return None
    try:
        observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return observed if observed.tzinfo else None
    except ValueError:
        return None


def is_stale(report, now):
    observed = observation_time(report)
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
    if not isinstance(value, str):
        return ""
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return f"<time>{at.astimezone(KST):%m/%d %H:%M:%S KST}</time>" if at.tzinfo else ""
    except ValueError:
        return ""


def recovery_page(report, unreadable=False, *, now=None):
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
        if last:
            summary += " · " + str(last.get("title") or last["step"])
        entries_html = "".join(
            f'<li><strong>{escape(str(item.get("title") or item["step"]))}</strong>'
            f'<span class="step-state {item["state"]}">{STATES[item["state"]]}</span>'
            f'{step_time(item.get("at"))}</li>' for item in entries
        )
        timeline = f"<section><h2>거점 복구 단계</h2><p>{escape(summary)}</p><ol>{entries_html}</ol></section>"
    rows = []
    for name, keys, runbook in CASES:
        present = [steps[key] for key in keys if key in steps]
        if present:
            evidence = ("<p>마지막 기록</p>" if stale else "") + "<ul>" + "".join(
                f"<li>{escape(str(item.get('title') or item['step']))} · {STATES[item['state']]}"
                f"{escape(' · ' + str(item['at'])) if item.get('at') else ''}</li>" for item in present
            ) + "</ul>"
        else:
            evidence = "<p>실행 증거 대기</p>"
        rows.append(f"<section><h2>{name}</h2><p>{runbook}</p>{evidence}</section>")
    kind = ("실시간 갱신 지연 · 현재 상태 미확인" if stale else
            "진행 중인 시험" if live else "보존 리허설" if report else "기록 대기")
    banner = "진행 기록을 읽을 수 없습니다." if unreadable else kind
    trial = escape(str(data.get("trial") or ""))
    observed = observation_time(data)
    updated = f"<p>증거 기준 {observed.astimezone(KST).strftime('%Y-%m-%d %H:%M:%S KST')}</p>" if observed else ""
    duration_values = data.get("durations_s")
    durations = []
    if isinstance(duration_values, dict) and not stale:
        for key, label in DURATIONS.items():
            seconds = duration_values.get(key)
            if type(seconds) in (int, float) and 0 <= seconds <= 86400 and isfinite(seconds):
                durations.append(f"<li>{label} · {seconds:.1f}초</li>")
    timing = f"<section><h2>복구 시간</h2><ul>{''.join(durations)}</ul></section>" if durations else ""
    return ('<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="10">'
            '<title>JAMMY 운영자 복구 진행</title><style>body{font:16px/1.55 system-ui;color:#18242d;'
            'background:#f5f7fa;margin:0}main{max-width:880px;margin:auto;padding:24px}section{background:white;'
            'padding:14px 20px;margin:12px 0;border:1px solid #dce3eb;border-radius:12px}'
            'h2{font-size:18px;margin:0}p,ul{margin:6px 0}ol{padding-left:1.5rem}'
            'ol li{padding:.5rem 0;border-bottom:1px solid #dce3eb}time{font-size:.87rem;margin-left:.5rem}'
            '.step-state{display:inline-block;border-radius:999px;padding:.1rem .5rem;margin-left:.5rem;'
            'font-size:.86rem;background:#edf1f6}.confirmed{background:#e2f4ea;color:#175f3e}'
            '.in_progress{background:#fff0d2;color:#774b00}.not_met{background:#fde7e5;color:#8b1c13}'
            '@media(prefers-color-scheme:dark){body{background:#0e1218;color:#e8ecf2}'
            'section{background:#161b23;border-color:#2a313c}ol li{border-color:#2a313c}'
            '.step-state{background:#222934}.confirmed{background:#13301f;color:#8fe3ae}'
            '.in_progress{background:#3a2a10;color:#ffcd71}.not_met{background:#3a1618;color:#ff9ba1}}'
            '</style><main><h1>복구 진행</h1>'
            f'<p>{banner}{" · " + trial if trial else ""} · 화면 10초 갱신</p>{updated}{timeline}{timing}' + "".join(rows) + "</main></html>")
