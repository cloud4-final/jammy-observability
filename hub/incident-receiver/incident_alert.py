"""Loopback Alertmanager receiver for read-only JAMMY incident explanations."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlencode, urlsplit

from automatic_investigation import (GrafanaPending, HolmesReview, InvestigationWorker,
                                     display as investigation_lines, display_settlement)
from b1_failure import ALERT_NAME as B1_FAILURE, MEDIA_TYPE as B1_FAILURE_MEDIA, authenticated, failure_event
from baseline import assess
from incident_coordinator import investigate
from incident_questions import CHAT_STYLES, answer, question_panel
from incident_retrieval import GroundedQuestions, LocalEvidenceModel
from incident_store import IncidentStore
import live_jetstream_stall
from live_logs import SCOPES
from public_status import read_public_status
from recovery_view import STYLES as RECOVERY_STYLES, read_history, read_progress, recovery_page
from settlement_investigation import OpenMetadataLineage, settlement_reference
from slack_delivery import SlackWebhook


MAX_REQUEST = 64 * 1024
MAX_EVIDENCE = 256 * 1024
ALERTS = {("JammyTrialCommandDeliveryMissing", "a"): "w3",
          ("JammyTrialReplayBacklog", "b"): "b2"}
SOURCE_HOSTS = {"teamjammyjammy.slack.com", "teamjammyjammy.atlassian.net"}
KST = timezone(timedelta(hours=9), "KST")
CLAIMS = {
    "allocation_blocked_by_active_curtailment": "선행 감축 지시가 설비 4곳에서 진행 중이어서 새 지시가 배분에서 제외됐습니다.",
    "accepted_then_expired_without_delivery": "라우터와 DB는 지시를 접수했습니다. 설비 전송과 ACK 없이 만료됐습니다.",
    "b_processor_backlog_retained_after_fence": "B 쓰기 차단 뒤 들어온 대상 배치는 B 스트림에서 원본을 읽을 수 있고 processor 처리 대기에 남았습니다.",
    "archiver_auth_backlog_is_separate": "보관기의 미확인 ACK는 별도 소비자의 객체 저장소 인증 문제입니다.",
    "no_match_in_checked_a_archive": "확인한 A 마감본 범위에서 대상 계량이 발견되지 않았습니다.",
}
UNKNOWN = {
    "runtime_expiry_threshold": "실환경 만료 기준",
    "exact_expiry_transition_time": "정확한 만료 전이 시각",
    "a_database_commit": "A DB 반영 여부",
    "b_workload_to_a_path": "B 작업 위치에서 A 수신 경로",
    "replay_outcome": "재주입 결과",
    "required_observations_missing_or_conflicting": "필수 증거 부족 또는 충돌",
    "missing_unusable_or_unmapped_evidence": "이 알림에서 확인할 수 있는 증거 부족",
}
CHECKS = {
    "read_runtime_expiry_setting_and_command_transition_timestamp": "dispatcher의 실환경 만료 설정과 DB 상태 전이 시각을 읽습니다.",
    "read_a_database_receipts_for_candidate_ids": "A DB에 대상 ID의 처리 영수증이 있는지 확인합니다.",
    "verify_b_workload_path_before_replay_decision": "B 작업 위치에서 A 수신 경로가 열려 있는지 확인합니다.",
    "request_missing_or_conflicting_read_only_evidence": "같은 경보 회차의 로그·DB 기록·큐 지표가 일치하는지 확인합니다.",
}
HOLD_REASONS = {
    "source_link_not_allowed": "허용된 근거 링크를 확인하지 못했습니다.",
    "evidence_missing": "해당 회차에 연결된 근거가 없습니다.",
    "evidence_unusable": "해당 회차의 근거를 검증하지 못했습니다.",
    "missing_or_conflicting_evidence": "필수 증거가 부족하거나 서로 일치하지 않습니다.",
    "alert_not_mapped": "이 경보를 처리할 조사 범위가 등록되지 않았습니다.",
    "collector_unavailable": "수집기 일부가 응답하지 않았습니다.",
    "not_configured": "수집기 일부가 연결되지 않았습니다.",
    "limit_reached": "로그 표본이 조회 한도에 도달했습니다.",
    "no_error_rows": "조회한 로그 표본에 오류 행이 없습니다.",
    "series_incomplete": "예상한 큐 지표가 모두 도착하지 않았습니다.",
    "stall_cause_unverified": "소비자 상태와 처리 권한·배포 이력의 인과관계를 확인하지 못했습니다.",
    "b1_failure_cause_unverified": "B1 정산 실패를 수신했습니다. 원인 판정은 보류합니다.",
}


class InvalidSourceLink(ValueError):
    pass


def alert_identity(alert):
    labels = alert["labels"]
    name, site = labels["alertname"], labels.get("site", "")
    fingerprint = alert["fingerprint"]
    started = datetime.fromisoformat(alert["startsAt"].replace("Z", "+00:00"))
    if (started.tzinfo is None or not re.fullmatch(r"[0-9a-f]{16}", fingerprint)
            or not re.fullmatch(r"[A-Za-z0-9_]{1,80}", name)
            or not re.fullmatch(r"[a-z0-9-]{0,30}", site)):
        raise ValueError("invalid alert identity")
    started_at = started.astimezone(timezone.utc).isoformat()
    key = hashlib.sha256(f"{fingerprint}/{started_at}".encode()).hexdigest()[:24]
    return {"id": key, "alertname": name, "site": site,
            "starts_at": started_at, "fingerprint": fingerprint}


def approved_url(url):
    if not isinstance(url, str) or not re.fullmatch(r"https://[a-z0-9.-]+/[A-Za-z0-9_./?=&%#-]+", url):
        return False
    return urlsplit(url).netloc in SOURCE_HOSTS


def enrich_claims(result, sources):
    claims = []
    for claim in result["claims"]:
        refs = [{"id": ref, "url": sources.get(ref)} for ref in claim["evidence_ids"]]
        if not refs or any(not approved_url(ref["url"]) for ref in refs):
            raise InvalidSourceLink("missing or invalid evidence link")
        claims.append({"text": CLAIMS[claim["code"]], "evidence": refs})
    return claims


def explain(alert, evidence_dir):
    incident = alert_identity(alert)
    kind = ALERTS.get((incident["alertname"], incident["site"]))
    reason = "alert_not_mapped"
    try:
        if kind is None:
            raise ValueError("unsupported alert")
        reason = "evidence_unusable"
        with (evidence_dir / (incident["id"] + ".json")).open("rb") as evidence:
            content = evidence.read(MAX_EVIDENCE + 1)
        if len(content) > MAX_EVIDENCE:
            raise ValueError("evidence file is too large")
        bundle = json.loads(content)
        if bundle["incident"] != incident or bundle["case"]["case_id"] != kind:
            raise ValueError("evidence belongs to a different alert or start time")
        result = assess(bundle["case"])
        claims = enrich_claims(result, bundle["evidence_urls"])
        reasons = ["missing_or_conflicting_evidence"] if result["status"] == "hold" else []
    except (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError) as error:
        if isinstance(error, InvalidSourceLink):
            reason = "source_link_not_allowed"
        elif isinstance(error, FileNotFoundError):
            reason = "evidence_missing"
        result = {"status": "hold", "unknowns": ["missing_unusable_or_unmapped_evidence"],
                  "next_checks": ["request_missing_or_conflicting_read_only_evidence"]}
        claims = []
        reasons = [reason]
    return {**incident, "status": result["status"], "claims": claims, "hold_reasons": reasons,
            "unknowns": [UNKNOWN[item] for item in result["unknowns"]],
            "next_checks": [CHECKS[check] for check in result["next_checks"]]}


def observation_reasons(observations):
    states = {item["state"] for item in observations.values()}
    reasons = []
    if "unavailable" in states:
        reasons.append("collector_unavailable")
    if "not_configured" in states:
        reasons.append("not_configured")
    logs = observations.get("logs", {})
    if logs.get("state") == "read":
        if logs["limit_reached"]:
            reasons.append("limit_reached")
        if not logs["error_rows_in_sample"]:
            reasons.append("no_error_rows")
    queues = observations.get("queues", {})
    if queues.get("state") == "read" and not queues["complete"]:
        reasons.append("series_incomplete")
    return reasons


def display_time(timestamp):
    return datetime.fromisoformat(timestamp).astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")


def display_start(report):
    return display_time(report["starts_at"])


def observation_lines(report):
    lines = []
    observations = report.get("observations", {})
    logs = observations.get("logs", {})
    if logs.get("state") == "read":
        lines.append(f"{logs['service']} 최근 {logs['window_minutes']}분 로그 표본 {logs['returned_rows']}건")
    elif logs:
        lines.append("로그 조회 결과 없음")
    queues = observations.get("queues", {})
    if queues.get("complete"):
        for name, stats in queues["max_by_consumer"].items():
            lines.append(f"{name} 최근 {queues['window_minutes']}분 최대 · 전달 대기 {stats['pending']:g}, 미ACK {stats['ack_pending']:g}")
    elif queues.get("state") == "read":
        lines.append(f"큐 지표 일부 수신 · {queues['series_received']}/{queues['series_expected']}")
    elif queues:
        lines.append("큐 지표 조회 결과 없음")
    if "jetstream_stall" in observations:
        lines.extend(live_jetstream_stall.summary(observations["jetstream_stall"]))
    return lines


def slack_preview(report):
    headline = "근거 확인" if report["status"] == "explained" else "원인 판단 보류"
    rows = [f"[{headline}] {report['alertname']} · {report['site'] or '거점 미상'}",
            f"사건 {report['id']} · 경보 시작 {display_start(report)}"]
    for claim in report["claims"]:
        refs = " ".join(f"<{ref['url']}|{ref['id']}>" for ref in claim["evidence"])
        rows.append(f"• {claim['text']} {refs}")
    rows.extend(f"• 미확인 · {unknown}" for unknown in report["unknowns"])
    rows.extend(f"• 자동 조회 · {line}" for line in observation_lines(report))
    rows.extend(f"• 다음 확인 · {check}" for check in report["next_checks"])
    return {"text": "\n".join(rows), "unfurl_links": False, "unfurl_media": False}


def report_claims(report):
    items = []
    for claim in report["claims"]:
        refs = " ".join(f'<a href="{escape(ref["url"], quote=True)}">{escape(ref["id"])}</a>'
                        for ref in claim["evidence"])
        items.append(f'<li>{escape(claim["text"])} {refs}</li>')
    return "".join(items)


def hold_reasons(report):
    return "".join(f"<li>{escape(HOLD_REASONS[reason])}</li>" for reason in report["hold_reasons"])


def trace_links(report, grafana_url):
    trace = report.get("observations", {}).get("jetstream_stall", {}).get("trace", {})
    if trace.get("state") != "verified":
        return ""
    started = datetime.fromisoformat(report["starts_at"])
    time_range = {"from": str(int((started - live_jetstream_stall.TRACE_WINDOW).timestamp() * 1000)),
                  "to": str(int((started + live_jetstream_stall.TRACE_WINDOW).timestamp() * 1000))}
    rows = []
    for trace_id in trace["ids"]:
        label = f"<code>{escape(trace_id)}</code>"
        if grafana_url:
            query = {"refId": "A", "datasource": {"uid": "tempo", "type": "tempo"},
                     "queryType": "traceId", "query": trace_id}
            panes = {"incident": {"datasource": "tempo", "queries": [query], "range": time_range}}
            params = urlencode({"panes": json.dumps(panes, separators=(",", ":")),
                                "schemaVersion": 1, "orgId": 1})
            url = escape(f"{grafana_url}/explore?{params}", quote=True)
            label = f'<a href="{url}">Grafana Tempo에서 열기</a> {label}'
        rows.append(f"<li>{label}</li>")
    return f"<h2>확인된 Tempo 추적</h2><ul>{''.join(rows)}</ul>"


def report_page(report, history_path=None, recovery_path="/ops/recovery", grafana_url=None, questions=False):
    title = "근거 확인" if report["status"] == "explained" else "원인 판단 보류"
    checks = "".join(f"<li>{escape(check)}</li>" for check in report["next_checks"])
    unknowns = "".join(f"<li>{escape(unknown)}</li>" for unknown in report["unknowns"])
    reasons = hold_reasons(report)
    hold = f"<h2>보류 근거</h2><ul>{reasons}</ul>" if reasons else ""
    observed = "".join(f"<li>{escape(line)}</li>" for line in observation_lines(report))
    evidence = f"<h2>관측 근거</h2><ul>{observed}</ul>" if observed else "<h2>관측 근거</h2><p>조회 근거 대기</p>"
    if result := report.get("automatic_investigation"):
        detail = "".join(f"<li>{escape(line)}</li>" for line in investigation_lines(result))
        evidence += f"<h2>자동 조사</h2><ul>{detail}</ul>"
    if result := report.get("settlement_investigation"):
        detail = "".join(f"<li>{escape(line)}</li>" for line in display_settlement(result))
        evidence += f"<h2>정산 원본 자동 조사</h2><ul>{detail}</ul>"
    name = escape(report["alertname"])
    when = display_start(report)
    checked = display_time(report["last_checked_at"])
    history = f'<a href="{escape(history_path, quote=True)}">판정 변경 이력 보기</a>' if history_path else ""
    recovery = f'<a href="{escape(recovery_path, quote=True)}">복구 진행 보기</a>' if recovery_path else ""
    state = "confirmed" if report["status"] == "explained" else "in_progress"
    verdict = report_claims(report)
    question_prompt = question_panel(report["id"]) if questions else ""
    chat_nav = '<a href="#incident-questions">장애 근거 채팅</a>' if questions else ""
    return (f'<!doctype html><html lang="ko"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{name}</title><style>{RECOVERY_STYLES}{CHAT_STYLES if questions else ""}</style>'
            '<div class="layout"><aside class="sidebar"><div class="brand">JAMMY 운영자 콘솔</div>'
            f'<nav aria-label="장애 대응">{recovery}<a class="current" href="#assessment">장애 설명</a>'
            f'{chat_nav}{history}</nav></aside><div class="work"><header class="top">'
            '<span>운영자 콘솔 › <b>장애 설명</b></span></header><main>'
            '<section class="workspace-heading"><div>'
            f'<h1>{name}</h1><p>경보 시작 {when} · 사건 ID <code>{escape(report["id"])}</code></p></div>'
            f'<div class="status {state}"><strong>{title}</strong><p>마지막 확인 {checked}</p></div></section>'
            f'{question_prompt}'
            '<div class="inspection"><div><section class="card" id="evidence">'
            f'{evidence}</section>{trace_links(report, grafana_url)}</div>'
            '<div><section class="card" id="assessment">'
            f'<h2>판정</h2>{"<ul>" + verdict + "</ul>" if verdict else ""}{hold}'
            f'<h2>미확인</h2><ul>{unknowns}</ul></section>'
            f'<section class="card"><h2>다음 확인</h2><ul>{checks}</ul></section></div>'
            '</div></main></div></div></html>')


def report_timeline(incident_id, reports, current_path=None, grafana_url=None):
    current_path = current_path or f"/incidents/{incident_id}"
    rows = []
    for report in reports:
        state = "근거 확인" if report["status"] == "explained" else "원인 판단 보류"
        first = display_time(report["first_checked_at"])
        last = display_time(report["last_checked_at"])
        rows.append(f"<li><h2>{state}</h2><p>최초 확인 {first}<br>마지막 확인 {last}</p>"
                    f"<ul>{report_claims(report)}{hold_reasons(report)}</ul>{trace_links(report, grafana_url)}</li>")
    return ('<!doctype html><html lang="ko"><meta charset="utf-8"><title>판정 변경 이력</title>'
            '<style>body{font:1.05rem system-ui;margin:3rem auto;max-width:46rem;padding:0 1rem}'
            'li{margin:.65rem 0}a{color:#115ea3}</style><main>'
            f'<h1>판정 변경 이력</h1><p>{escape(reports[0]["alertname"])} · 최근 변경부터</p>'
            f'<p><a href="{escape(current_path, quote=True)}">현재 판정 보기</a></p>'
            f'<ol>{"".join(rows)}</ol></main></html>')


class Receiver:
    def __init__(self, evidence_dir, victorialogs=None, slack=None, dr_progress=None, *, victoriametrics=None,
                 public_status_file=None, dr_progress_file=None, incident_db=None, b_stall_slack=False,
                 tempo=None, grafana_url=None, automatic_investigation=False, settlement_investigation=False,
                 b1_publisher_token=None):
        if b_stall_slack and (slack is None or incident_db is None):
            raise ValueError("B stall Slack delivery requires a webhook and persistent incident storage")
        self.evidence_dir = evidence_dir
        self.victorialogs = victorialogs
        self.victoriametrics = victoriametrics
        self.tempo = tempo
        if grafana_url is not None and not re.fullmatch(r"https?://[a-z0-9.-]+(?::[0-9]{1,5})?/?", grafana_url):
            raise ValueError("Expected the Grafana origin without a path or credentials")
        self.grafana_url = grafana_url.rstrip("/") if grafana_url else None
        self.slack = slack
        self.b_stall_slack = b_stall_slack
        self.dr_progress = dr_progress
        self.dr_progress_file = dr_progress_file
        self.public_status_file = public_status_file
        self.reports = OrderedDict()
        self.store = IncidentStore(incident_db) if incident_db is not None else None
        if automatic_investigation and self.store is None:
            raise ValueError("Automatic investigation requires persistent incident storage")
        if settlement_investigation and not automatic_investigation:
            raise ValueError("Settlement investigation requires the automatic investigation worker")
        if b1_publisher_token is not None and not settlement_investigation:
            raise ValueError("B1 failure publication requires settlement investigation")
        self.automatic_investigation = automatic_investigation
        self.settlement_investigation = settlement_investigation
        self.b1_publisher_token = b1_publisher_token

    def ingest_b1_failure(self, event):
        alert, settlement_id = failure_event(event)
        report = explain(alert, self.evidence_dir)
        key = report["id"]
        if self.store.latest(key) is None:
            report["last_checked_at"] = datetime.now(timezone.utc).isoformat()
            report["hold_reasons"] = ["b1_failure_cause_unverified"]
            report["next_checks"] = ["B1 정산 오류를 수신했습니다. 작업 로그와 동일 정산의 봉인을 대조합니다."]
            report["unknowns"] = ["정산 오류의 근본 원인"]
            probe = {"settlement_id": settlement_id, "explain": True}
            self.store.record({key: report}, {f"settlement:{key}": probe})
        return key

    def report(self, incident_id):
        if self.store is None:
            return self.reports.get(incident_id)
        return self.store.latest(incident_id)

    def recent_reports(self):
        if self.store is None:
            return list(self.reports.values())[-6:][::-1]
        try:
            return self.store.recent()
        except (OSError, ValueError, sqlite3.Error):
            return []

    def ingest(self, payload):
        if (not isinstance(payload, dict) or payload.get("version") != "4"
                or not isinstance(payload.get("alerts"), list) or len(payload["alerts"]) > 32):
            raise ValueError("expected an Alertmanager v4 alert group with at most 32 alerts")
        firing = []
        for alert in payload["alerts"]:
            if alert["status"] not in ("firing", "resolved"):
                raise ValueError("invalid alert status")
            if alert["status"] == "firing":
                firing.append((alert, alert_identity(alert)["id"]))
        delivered = {}
        investigations = {}
        for alert, key in firing:
            if key in delivered:
                continue
            report = explain(alert, self.evidence_dir)
            if self.settlement_investigation:
                if settlement_id := settlement_reference(self.evidence_dir, alert_identity(alert)):
                    investigations[f"settlement:{key}"] = {"settlement_id": settlement_id}
            if (report["alertname"], report["site"]) in SCOPES:
                observations = investigate(report, self.victorialogs, self.victoriametrics)
                report["observations"] = observations
                report["live_observation"] = observations["logs"]
                report["hold_reasons"] = observation_reasons(observations) or ["evidence_missing"]
            elif live_jetstream_stall.matches(alert["labels"]):
                now = datetime.now(timezone.utc)
                stall = live_jetstream_stall.observe(self.victorialogs, self.victoriametrics, now)
                if self.tempo:
                    past = self.report(key) or {}
                    trace = past.get("observations", {}).get("jetstream_stall", {}).get("trace", {})
                    if trace.get("state") != "verified":
                        started = datetime.fromisoformat(report["starts_at"])
                        trace = live_jetstream_stall.correlate_trace(self.victorialogs, self.tempo, started, now)
                    stall["trace"] = trace
                    stall["trace_state"] = trace["state"]
                report["observations"] = {"jetstream_stall": stall}
                if self.automatic_investigation and stall["observed_symptom"] == "stall_condition_confirmed":
                    investigations[key] = {"at": now.isoformat(), "pending": stall["metrics"]["pending"]["value"]}
                report["hold_reasons"] = ["stall_cause_unverified"]
                report["unknowns"] = ["B processor가 대기 모드로 내려갔는지, 다른 조건으로 처리되지 않았는지 미확인"]
                report["next_checks"] = ["B processor 배포 개수 변경, A/B 인수·복귀, 같은 구간의 마감·재주입 결과를 대조합니다."]
            report["last_checked_at"] = datetime.now(timezone.utc).isoformat()
            delivered[key] = report
        if delivered and self.store is not None:
            self.store.record(delivered, investigations)
        outputs = []
        for key, report in delivered.items():
            if self.store is None:
                self.reports[key] = report
                self.reports.move_to_end(key)
                if len(self.reports) > 128:
                    self.reports.popitem(last=False)
            preview = slack_preview(report)
            result = {"report": report, "slack_preview": preview,
                      "portal_preview_path": f"/incidents/{key}", "status_path": "/public/status"}
            stall = report.get("observations", {}).get("jetstream_stall")
            trial_alert = (report["alertname"], report["site"]) in ALERTS.keys() | SCOPES.keys()
            should_send = stall is not None if self.b_stall_slack else trial_alert
            if self.slack and should_send:
                facts = [report["status"], report["claims"]]
                if stall is not None:
                    facts.append(stall["observed_symptom"])
                    if stall.get("trace", {}).get("state") == "verified":
                        facts.append(stall["trace"]["ids"])
                judgement = json.dumps(facts, sort_keys=True)
                revision = hashlib.sha256(judgement.encode()).hexdigest()
                result["slack_delivery"] = self.slack.send(key, preview, revision=revision, store=self.store)
            outputs.append(result)
        return outputs


def handler(receiver, question_answer=answer):
    ingest_lock = Lock()

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(3)

        def respond(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path == "/alerts" and self.headers.get_content_type() == B1_FAILURE_MEDIA:
                try:
                    if receiver.b1_publisher_token is None:
                        self.send_error(404)
                        return
                    if not authenticated(receiver.b1_publisher_token, self.headers.get("Authorization", "")):
                        self.send_error(403)
                        return
                    size = int(self.headers.get("Content-Length", ""))
                    if not 0 < size <= 2048:
                        self.send_error(413)
                        return
                    event = json.loads(self.rfile.read(size))
                    with ingest_lock:
                        key = receiver.ingest_b1_failure(event)
                except (ValueError, TypeError, TimeoutError):
                    self.send_error(400, "Invalid B1 failure receipt")
                    return
                except (OSError, sqlite3.Error):
                    self.send_error(503, "Incident storage unavailable")
                    return
                self.respond(202, json.dumps({"id": key}).encode(), "application/json")
                return
            question_route = re.fullmatch(r"/ops/incidents/([0-9a-f]{24})/question", self.path)
            if question_route:
                try:
                    size = int(self.headers.get("Content-Length", ""))
                    if not 0 < size <= 2048:
                        self.send_error(413)
                        return
                    report = receiver.report(question_route[1])
                    if report is None:
                        self.send_error(404)
                        return
                    body = self.rfile.read(size)
                    content = self.headers.get_content_type()
                    if content == "application/json":
                        question = json.loads(body)["question"]
                    elif content == "application/x-www-form-urlencoded":
                        question, = parse_qs(body.decode(), max_num_fields=2)["question"]
                    else:
                        self.send_error(415)
                        return
                    result = question_answer(report, question)
                except (ValueError, TypeError, KeyError):
                    self.send_error(400, "Invalid incident question")
                    return
                except (OSError, sqlite3.Error):
                    self.send_error(503, "Incident storage unavailable")
                    return
                if content == "application/x-www-form-urlencoded":
                    text = escape(result["text"])
                    refs = escape(", ".join(result["evidence"]))
                    back = f"/ops/incidents/{question_route[1]}/explain"
                    html = f'<!doctype html><html lang="ko"><meta charset="utf-8"><p>{text}</p><p>{refs}</p><p><a href="{back}">사건으로 돌아가기</a></p></html>'
                    self.respond(200, html.encode(), "text/html; charset=utf-8")
                else:
                    self.respond(200, json.dumps(result, ensure_ascii=False).encode(), "application/json")
                return
            if self.path != "/alerts":
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", ""))
                if size <= 0 or size > MAX_REQUEST:
                    self.send_error(413)
                    return
                notification = json.loads(self.rfile.read(size))
                with ingest_lock:
                    reports = receiver.ingest(notification)
            except (ValueError, TypeError, KeyError, AttributeError, TimeoutError):
                self.send_error(400, "Invalid alert notification")
                return
            except (OSError, sqlite3.Error):
                self.send_error(503, "Incident storage unavailable")
                return
            self.respond(200, json.dumps({"incidents": reports}, ensure_ascii=False).encode(),
                         "application/json; charset=utf-8")

        def do_GET(self):
            archive = re.fullmatch(r"/ops/recovery\?run=([0-9a-f]{32})", self.path)
            if self.path == "/ops/recovery" or archive:
                source = receiver.dr_progress_file
                history = read_history(source.parent / "dr-history", MAX_EVIDENCE) if source else {}
                if archive:
                    key = archive.group(1)
                    if key not in history:
                        self.send_error(404, "Recovery run unavailable")
                        return
                    body = recovery_page(history[key], grafana_url=receiver.grafana_url,
                                         history=history, selected=key)
                    self.respond(200, body.encode(), "text/html; charset=utf-8")
                    return
            if self.path in {"/dr-progress", "/ops/dr-progress", "/ops/recovery"}:
                progress = receiver.dr_progress
                try:
                    if receiver.dr_progress_file is not None:
                        progress = read_progress(receiver.dr_progress_file, MAX_EVIDENCE)
                except FileNotFoundError:
                    progress = None
                except (OSError, ValueError, TypeError):
                    if self.path == "/ops/recovery":
                        self.respond(503, recovery_page(None, unreadable=True).encode(), "text/html; charset=utf-8")
                    else:
                        self.send_error(503, "Recovery evidence unavailable")
                    return
                if self.path == "/ops/recovery":
                    page = recovery_page(progress, grafana_url=receiver.grafana_url,
                                         incidents=receiver.recent_reports(), history=history)
                    self.respond(200, page.encode(), "text/html; charset=utf-8")
                elif progress is None:
                    self.send_error(404)
                else:
                    body = json.dumps(progress, ensure_ascii=False).encode()
                    self.respond(200, body, "application/json; charset=utf-8")
                return
            if self.path == "/public/status":
                body = json.dumps(read_public_status(receiver.public_status_file)).encode()
                self.respond(200, body, "application/json")
                return
            route = re.fullmatch(r"/(ops/)?incidents/([0-9a-f]{24})(/history|/timeline|/explain)?", self.path)
            if route is None:
                self.send_error(404)
                return
            ops, incident_id, view = route.groups()
            try:
                if view in {"/history", "/timeline"}:
                    reports = receiver.store.history(incident_id) if ops and receiver.store is not None else []
                    if not reports:
                        self.send_error(404)
                    elif view == "/history":
                        self.respond(200, json.dumps({"reports": reports}, ensure_ascii=False).encode(),
                                     "application/json; charset=utf-8")
                    else:
                        self.respond(200, report_timeline(incident_id, reports, grafana_url=receiver.grafana_url).encode(),
                                     "text/html; charset=utf-8")
                    return
                report = receiver.report(incident_id)
                if ops and report is not None and receiver.automatic_investigation:
                    if result := receiver.store.investigation(incident_id):
                        report["automatic_investigation"] = result
                    if receiver.settlement_investigation:
                        if result := receiver.store.investigation(f"settlement:{incident_id}"):
                            report["settlement_investigation"] = result
            except (OSError, sqlite3.Error):
                self.send_error(503, "Incident storage unavailable")
                return
            if report is None or (not ops and report["alertname"] == B1_FAILURE):
                self.send_error(404)
            elif view == "/explain":
                if not ops:
                    self.send_error(404)
                    return
                timeline = f"/ops/incidents/{incident_id}/timeline" if receiver.store is not None else None
                page = report_page(report, history_path=timeline, grafana_url=receiver.grafana_url, questions=True)
                self.respond(200, page.encode(), "text/html; charset=utf-8")
            elif ops:
                judgement = {"state": "cause_confirmed" if report["status"] == "explained" else "on_hold",
                             "hold_reasons": report["hold_reasons"]}
                self.respond(200, json.dumps({**report, "judgement": judgement}, ensure_ascii=False).encode(),
                             "application/json; charset=utf-8")
            else:
                timeline = f"/ops/incidents/{incident_id}/timeline" if receiver.store is not None else None
                page = report_page(report, history_path=timeline, grafana_url=receiver.grafana_url)
                self.respond(200, page.encode(), "text/html; charset=utf-8")

    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--port", default=18087, type=int)
    parser.add_argument("--victorialogs", help="approved loopback VictoriaLogs endpoint")
    parser.add_argument("--victoriametrics", help="approved loopback VictoriaMetrics endpoint")
    parser.add_argument("--tempo", help="approved loopback Tempo endpoint")
    parser.add_argument("--grafana-url", help="operator Grafana origin for verified trace links")
    parser.add_argument("--slack-webhook-file", type=Path, help="operator-approved incoming webhook file")
    parser.add_argument("--b-stall-slack", "--b-stall-slack-trial", action="store_true",
                        help="enable Slack explanations for B raw-b processor stalls only")
    parser.add_argument("--dr-progress-file", type=Path, help="read-only DR report from dr_progress.py")
    parser.add_argument("--incident-db", type=Path, help="local SQLite file for incident report history")
    parser.add_argument("--public-status-file", type=Path, help="snapshot refreshed by a trusted portal probe")
    parser.add_argument("--question-model-port", type=int, default=os.getenv("JAMMY_INCIDENT_MODEL_PORT"),
                        help="approved loopback model server port")
    parser.add_argument("--question-model-name", default=os.getenv("JAMMY_INCIDENT_MODEL_NAME"),
                        help="name of the approved local model")
    parser.add_argument("--question-standby-port", type=int, default=os.getenv("JAMMY_INCIDENT_QUESTION_STANDBY_PORT") or None)
    parser.add_argument("--question-standby-name", default=os.getenv("JAMMY_INCIDENT_QUESTION_STANDBY_NAME") or None)
    parser.add_argument("--investigation-mcp", type=Path, default=os.getenv("JAMMY_INCIDENT_GRAFANA_MCP"))
    parser.add_argument("--investigation-datasource", default=os.getenv("JAMMY_INCIDENT_GRAFANA_DATASOURCE"))
    parser.add_argument("--investigation-token-file", type=Path, default=os.getenv("JAMMY_INCIDENT_GRAFANA_TOKEN_FILE"))
    parser.add_argument("--investigation-model-port", type=int, default=os.getenv("JAMMY_INCIDENT_INVESTIGATION_MODEL_PORT"))
    parser.add_argument("--investigation-model-name", default=os.getenv("JAMMY_INCIDENT_INVESTIGATION_MODEL_NAME"))
    parser.add_argument("--investigation-standby-port", type=int, default=os.getenv("JAMMY_INCIDENT_STANDBY_PORT") or None)
    parser.add_argument("--investigation-standby-name", default=os.getenv("JAMMY_INCIDENT_STANDBY_NAME") or None)
    parser.add_argument("--investigation-holmes-port", type=int, default=os.getenv("JAMMY_INCIDENT_HOLMES_PORT") or None)
    parser.add_argument("--investigation-holmes-model", default=os.getenv("JAMMY_INCIDENT_HOLMES_MODEL") or None)
    parser.add_argument("--investigation-catalog-port", type=int, default=os.getenv("JAMMY_INCIDENT_CATALOG_PORT") or None)
    parser.add_argument("--investigation-catalog-email", default=os.getenv("JAMMY_INCIDENT_CATALOG_EMAIL") or None)
    parser.add_argument("--investigation-catalog-password-file", type=Path,
                        default=os.getenv("JAMMY_INCIDENT_CATALOG_PASSWORD_FILE") or None)
    parser.add_argument("--b1-publisher-token-file", type=Path,
                        default=os.getenv("JAMMY_B1_INCIDENT_PUBLISHER_TOKEN_FILE") or None)
    args = parser.parse_args()
    if any((args.investigation_catalog_port, args.investigation_catalog_email, args.investigation_catalog_password_file)):
        if not all((args.investigation_mcp, args.investigation_catalog_port, args.investigation_catalog_email,
                    args.investigation_catalog_password_file)):
            parser.error("Configure the investigation worker, loopback catalog and its read-only account together")
    if args.b_stall_slack and not (args.slack_webhook_file and args.incident_db):
        parser.error("--b-stall-slack requires --slack-webhook-file and --incident-db")
    slack = SlackWebhook(args.slack_webhook_file) if args.slack_webhook_file else None
    receiver = Receiver(args.evidence_dir, args.victorialogs, slack, victoriametrics=args.victoriametrics,
                        public_status_file=args.public_status_file, dr_progress_file=args.dr_progress_file,
                        incident_db=args.incident_db, b_stall_slack=args.b_stall_slack,
                        tempo=args.tempo, grafana_url=args.grafana_url,
                        automatic_investigation=args.investigation_mcp is not None,
                        settlement_investigation=args.investigation_catalog_port is not None,
                        b1_publisher_token=args.b1_publisher_token_file)
    if (args.question_model_port is None) != (args.question_model_name is None):
        parser.error("Configure both the question model port and name")
    if (args.question_standby_port is None) != (args.question_standby_name is None):
        parser.error("Configure both the standby question model port and name")
    if args.question_standby_port is not None and args.question_model_port is None:
        parser.error("Configure the primary question model before the standby model")
    server_type, question_answer = HTTPServer, answer
    if args.question_model_port is not None:
        standby_question = (LocalEvidenceModel(args.question_standby_port, args.question_standby_name)
                            if args.question_standby_port is not None else None)
        question_answer = GroundedQuestions(LocalEvidenceModel(args.question_model_port, args.question_model_name),
                                            standby_question)
        server_type = ThreadingHTTPServer
    worker = None
    if args.investigation_mcp is not None:
        if not all((args.grafana_url, args.investigation_datasource, args.investigation_token_file,
                    args.investigation_model_port, args.investigation_model_name, args.victoriametrics)):
            parser.error("Automatic investigation needs Grafana credentials, datasource, metrics and a local model bridge")
        if (args.investigation_standby_port is None) != (args.investigation_standby_name is None):
            parser.error("Configure both the standby investigation model port and name")
        if (args.investigation_holmes_port is None) != (args.investigation_holmes_model is None):
            parser.error("Configure both the loopback HolmesGPT port and model name")
        standby = None
        if args.investigation_standby_port is not None:
            standby = LocalEvidenceModel(args.investigation_standby_port, args.investigation_standby_name)
        holmes = None
        if args.investigation_holmes_port is not None:
            holmes = HolmesReview(args.investigation_holmes_port, args.investigation_holmes_model)
        catalog = None
        if args.investigation_catalog_port is not None:
            catalog = OpenMetadataLineage(args.investigation_catalog_port, args.investigation_catalog_email,
                                          args.investigation_catalog_password_file)
        worker = InvestigationWorker(
            receiver.store,
            GrafanaPending(args.investigation_mcp, args.grafana_url, args.investigation_datasource,
                           args.investigation_token_file),
            LocalEvidenceModel(args.investigation_model_port, args.investigation_model_name),
            standby,
            holmes,
            catalog,
        )
    with server_type(("127.0.0.1", args.port), handler(receiver, question_answer)) as server:
        if worker is not None:
            worker.thread.start()
        try:
            server.serve_forever()
        finally:
            if worker is not None:
                worker.stop.set()
                worker.thread.join()
