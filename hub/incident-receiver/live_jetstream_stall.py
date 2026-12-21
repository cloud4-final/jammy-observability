"""Read bounded evidence for the Site B raw-b processor stall alert."""

from base64 import b64decode
from binascii import Error as Base64Error
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from math import isfinite
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler


ALERT, SITE, STREAM, CONSUMER = "JetStreamConsumerStalled", "jammy-b", "raw-b", "processor"
SCOPE = f'site="{SITE}",stream_name="{STREAM}",consumer_name="{CONSUMER}"'
DEPLOYMENT = f'site="{SITE}",namespace="jammy",deployment="jammy-platform-processor"'
QUERIES = {
    "firing": f'ALERTS{{alertname="{ALERT}",alertstate="firing",{SCOPE}}}',
    "pending": f"max(jetstream_consumer_num_pending{{{SCOPE}}})",
    "ack_pending": f"max(jetstream_consumer_num_ack_pending{{{SCOPE}}})",
    "ack_floor_advance_5m": f"max(increase(jetstream_consumer_ack_floor_consumer_seq{{{SCOPE}}}[5m]))",
    "stream_last_seq": f'max(jetstream_stream_last_seq{{site="{SITE}",stream_name="{STREAM}"}})',
    "ack_floor_stream_seq": f"max(jetstream_consumer_ack_floor_stream_seq{{{SCOPE}}})",
    "desired_replicas": f"max(kube_deployment_spec_replicas{{{DEPLOYMENT}}})",
    "available_replicas": f"max(kube_deployment_status_replicas_available{{{DEPLOYMENT}}})",
    "site_a_dispatcher_leaders": 'sum(jammy_dispatcher_is_leader{site="jammy-a"})',
}
LOG_QUERY = (f'site:="{SITE}" AND namespace:="jammy" AND service:="{CONSUMER}"'
             ' | fields _time, level, trace_id, stream, consumer')
ROW_LIMIT = 24
BYTE_LIMIT = 96 * 1024
TRACE_BYTE_LIMIT = 512 * 1024
TRACE_LIMIT = 3
TRACE_ID = re.compile(r"[0-9a-f]{32}")
TRACE_WINDOW = timedelta(minutes=5)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def matches(labels):
    return tuple(labels.get(key) for key in ("alertname", "site", "stream_name", "consumer_name")) == (
        ALERT, SITE, STREAM, CONSUMER,
    )


def get(base, path, params, *, limit=BYTE_LIMIT, timeout=4):
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/?", base):
        raise ValueError("The telemetry source must use the approved loopback tunnel")
    client = build_opener(ProxyHandler({}), NoRedirect())
    with client.open(base.rstrip("/") + path + "?" + urlencode(params), timeout=timeout) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("The scoped telemetry response exceeded its byte limit")
    return raw


def measure(base, expression, at):
    data = json.loads(get(base, "/api/v1/query", {"query": expression, "time": at.timestamp(), "timeout": "3s"}))
    rows = data["data"]["result"]
    if data["status"] != "success" or data["data"]["resultType"] != "vector" or len(rows) > 1:
        raise ValueError("Expected at most one scoped telemetry series")
    if not rows:
        return {"state": "no_series", "value": None}
    value = float(rows[0]["value"][1])
    if not isfinite(value) or value < 0:
        raise ValueError("Invalid measurement")
    return {"state": "read", "value": value}


def read_queue_rows(base, start, end):
    params = {"query": LOG_QUERY, "start": start.isoformat(), "end": end.isoformat(),
              "limit": str(ROW_LIMIT)}
    rows = [json.loads(line) for line in get(base, "/select/logsql/query", params).splitlines() if line.strip()]
    if len(rows) > ROW_LIMIT or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Log response exceeded the scope")
    return rows


def read_logs(base, at):
    rows = read_queue_rows(base, at - TRACE_WINDOW, at)
    return {"state": "read", "sample_rows": len(rows), "limit_reached": len(rows) == ROW_LIMIT,
            "trace_ids_with_matching_queue_labels": sum(bool(row.get("trace_id")) and row.get("stream") == STREAM
                                                        and row.get("consumer") == CONSUMER for row in rows)}


def span_trace_id(value):
    if isinstance(value, str):
        if TRACE_ID.fullmatch(value):
            return value
        try:
            return b64decode(value, validate=True).hex()
        except (Base64Error, ValueError):
            pass
    return None


def trace_exists(base, trace_id, start, end):
    try:
        data = json.loads(get(base, "/api/traces/" + trace_id, {
            "start": int(start.timestamp()), "end": int(end.timestamp()) + 1,
        }, limit=TRACE_BYTE_LIMIT, timeout=2))
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    if not isinstance(data, dict):
        raise ValueError("Unexpected Tempo trace response")
    batches = data.get("batches", data.get("resourceSpans"))
    if not isinstance(batches, list):
        raise ValueError("Unexpected Tempo trace response")
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    return any(span_trace_id(span["traceId"]) == trace_id
               and start_ns <= int(span["startTimeUnixNano"]) <= end_ns
               for batch in batches for scope in batch.get("scopeSpans", [])
               for span in scope.get("spans", []))


def correlate_trace(logs, tempo, started, now):
    if logs is None or tempo is None:
        return {"state": "not_configured", "ids": []}
    start, end = started - TRACE_WINDOW, min(now, started + TRACE_WINDOW)
    if end <= start:
        return {"state": "no_match", "ids": []}
    try:
        rows = read_queue_rows(logs, start, end)
    except (OSError, KeyError, TypeError, ValueError):
        return {"state": "unavailable", "ids": []}
    ids = []
    for row in rows:
        trace_id = row.get("trace_id")
        if (row.get("stream") == STREAM and row.get("consumer") == CONSUMER
                and isinstance(trace_id, str) and TRACE_ID.fullmatch(trace_id)
                and trace_id != "0" * 32 and trace_id not in ids):
            ids.append(trace_id)
            if len(ids) == TRACE_LIMIT:
                break
    if not ids:
        return {"state": "no_match", "ids": []}
    with ThreadPoolExecutor(max_workers=len(ids)) as pool:
        futures = {key: pool.submit(collect, trace_exists, tempo, key, start, end) for key in ids}
        outcomes = {key: future.result() for key, future in futures.items()}
    verified = sorted(key for key, result in outcomes.items() if result is True)
    state = "no_match"
    if verified:
        state = "verified"
    elif any(isinstance(result, dict) for result in outcomes.values()):
        state = "unavailable"
    return {"state": state, "ids": verified}


def collect(fetch, endpoint, *args):
    if endpoint is None:
        return {"state": "not_configured", "value": None}
    try:
        return fetch(endpoint, *args)
    except (OSError, KeyError, TypeError, ValueError):
        return {"state": "unavailable", "value": None}


def decide(metrics):
    firing, pending, progress = [metrics[key]["value"] for key in ("firing", "pending", "ack_floor_advance_5m")]
    if firing == 1 and pending is not None and pending > 0 and progress == 0:
        return "stall_condition_confirmed"
    return "stall_condition_not_confirmed"


def observe(logs_endpoint, metrics_endpoint, at):
    with ThreadPoolExecutor(max_workers=6) as pool:
        logs = pool.submit(collect, read_logs, logs_endpoint, at)
        measurements = {key: pool.submit(collect, measure, metrics_endpoint, query, at)
                        for key, query in QUERIES.items()}
        metrics = {key: result.result() for key, result in measurements.items()}
        logs = logs.result()
    return {"scope": [SITE, STREAM, CONSUMER], "metrics": metrics, "logs": logs,
            "observed_symptom": decide(metrics), "trace_state": "unverified"}


def summary(observation):
    label = {"stall_condition_confirmed": "소비자 정체 조건 확인",
             "stall_condition_not_confirmed": "현재 관측에서 소비자 정체 조건 미확인"}
    rows = [f"{SITE} {STREAM}/{CONSUMER} · {label[observation['observed_symptom']]}"]
    fields = {"pending": "전달 대기", "ack_pending": "ACK 대기", "ack_floor_advance_5m": "5분 ACK 순번 증가",
              "stream_last_seq": "스트림 끝", "ack_floor_stream_seq": "ACK 완료 스트림 순번",
              "desired_replicas": "B processor 목표 Pod", "available_replicas": "B processor 가용 Pod"}
    for key, title in fields.items():
        item = observation["metrics"][key]
        value = f'{item["value"]:g}' if item["state"] == "read" else "미확인"
        rows.append(f"{title} {value}")
    logs = observation["logs"]
    if logs["state"] == "read":
        rows.append(f"5분 로그 표본 {logs['sample_rows']}건")
    else:
        rows.append("로그 조회 결과 없음")
    trace = observation.get("trace", {})
    if trace.get("state") == "verified":
        rows.append(f"같은 사건의 큐 로그와 Tempo 추적 {len(trace['ids'])}건 일치")
    else:
        rows.append("연결된 추적 미확인")
    return rows
