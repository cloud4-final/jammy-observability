"""Operator preview of recovery coverage and verified progress."""

import json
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


def read_progress(path, max_bytes):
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
    return data


def recovery_page(report, unreadable=False):
    steps = {item["step"]: item for item in (report or {}).get("steps", [])}
    rows = []
    for name, keys, runbook in CASES:
        present = [steps[key] for key in keys if key in steps]
        if present:
            evidence = "<ul>" + "".join(
                f"<li>{escape(str(item.get('title') or item['step']))} · {STATES[item['state']]}"
                f"{escape(' · ' + str(item['at'])) if item.get('at') else ''}</li>" for item in present
            ) + "</ul>"
        else:
            evidence = "<p>실행 증거 대기</p>"
        rows.append(f"<section><h2>{name}</h2><p>{runbook}</p>{evidence}</section>")
    kind = ("진행 중인 시험" if (report or {}).get("mode") == "live" else
            "보존 리허설" if report else "기록 대기")
    banner = "진행 기록을 읽을 수 없습니다." if unreadable else kind
    trial = escape(str((report or {}).get("trial") or ""))
    return ('<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="10">'
            '<title>JAMMY 운영자 복구 진행</title><style>body{font:16px/1.55 system-ui;color:#18242d;'
            'background:#f5f7fa;margin:0}main{max-width:880px;margin:auto;padding:24px}section{background:white;'
            'padding:14px 20px;margin:12px 0;border:1px solid #dce3eb;border-radius:8px}'
            'h2{font-size:18px;margin:0}p,ul{margin:6px 0}</style><main><h1>복구 진행</h1>'
            f'<p>{banner}{" · " + trial if trial else ""} · 10초 갱신</p>' + "".join(rows) + "</main></html>")
