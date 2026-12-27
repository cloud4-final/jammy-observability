"""Read-only observation and evidence selection for an admitted incident."""

import asyncio
import http.client
import json
import logging
import math
import sqlite3
from threading import Event, Thread
from urllib.parse import urlsplit

from live_jetstream_stall import QUERIES
from settlement_investigation import EVIDENCE_ID as SETTLEMENT_EVIDENCE_ID


QUESTION = "확인된 계량 처리 대기 근거는 무엇인가요?"
FACT = "계량 배치는 처리 대기에 남았습니다."
SETTLEMENT_QUESTION = "정산 원본 봉인 근거는 무엇인가요?"
SETTLEMENT_FACT = "동일한 정산의 원본 봉인 연결을 확인했습니다."
EVIDENCE_ID = "grafana-b-processor-pending"
TOOL = "query_prometheus"
LOG = logging.getLogger(__name__)
MODEL_ERRORS = (http.client.HTTPException, OSError, ValueError, TypeError, KeyError, IndexError)
CATALOG_ERRORS = MODEL_ERRORS + (AttributeError,)


class GrafanaPending:
    def __init__(self, executable, url, datasource, token_file=None):
        target = urlsplit(url)
        if (target.scheme not in {"http", "https"} or not target.hostname or target.username
                or target.password or target.query or target.fragment or target.path not in {"", "/"}):
            raise ValueError("Configure a Grafana origin without credentials")
        if not datasource:
            raise ValueError("Configure the approved Grafana datasource UID")
        self.executable = executable.resolve(strict=True)
        self.url = url
        self.datasource = datasource
        self.token_file = token_file

    def __call__(self, at):
        return asyncio.run(asyncio.wait_for(self.query(at), timeout=10))

    async def query(self, at):
        env = {"GRAFANA_URL": self.url}
        if self.token_file is not None:
            env["GRAFANA_SERVICE_ACCOUNT_TOKEN_FILE"] = str(self.token_file)
        process = await asyncio.create_subprocess_exec(
            str(self.executable), "--disable-write", "--enabled-tools=prometheus", "--usage-stats=disabled",
            env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=64 * 1024,
        )

        async def send(method, params, request_id=None):
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if request_id is not None:
                message["id"] = request_id
            process.stdin.write(json.dumps(message).encode() + b"\n")
            await process.stdin.drain()
            if request_id is None:
                return None
            while line := await process.stdout.readline():
                reply = json.loads(line)
                if reply.get("id") == request_id:
                    return reply["result"]
            raise OSError("Grafana MCP closed before answering")

        try:
            await send("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                      "clientInfo": {"name": "jammy-incident-receiver", "version": "1"}}, 1)
            await send("notifications/initialized", {})
            result = await send("tools/call", {"name": TOOL, "arguments": {
                "datasourceUid": self.datasource, "expr": QUERIES["pending"], "queryType": "instant", "endTime": at,
            }}, 2)
            if result.get("isError"):
                raise ValueError("Grafana MCP could not retrieve the scoped measurement")
            structured = result.get("structuredContent")
            if structured is None:
                structured = json.loads(result["content"][0]["text"])
            rows = structured["data"]
            if structured.get("warnings") or len(rows) != 1:
                raise ValueError("Grafana MCP must return one complete scoped series")
            pending = float(rows[0]["value"][1])
            if not math.isfinite(pending) or pending < 0:
                raise ValueError("Invalid queue measurement")
            return pending
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()


class HolmesReview:
    def __init__(self, port, model):
        if not 1 <= port <= 65535 or not model:
            raise ValueError("Configure a loopback HolmesGPT port and approved model name")
        self.port = port
        self.model = model

    def __call__(self, pending):
        candidate = {"id": EVIDENCE_ID, "observed_pending": pending, "two_queries_agree": True}
        return self.review(candidate, "queue symptom")

    def settlement(self, seal_count):
        candidate = {"id": SETTLEMENT_EVIDENCE_ID, "verified_upstream_seals": seal_count}
        return self.review(candidate, "settlement lineage")

    def review(self, candidate, subject):
        evidence_id = candidate["id"]
        payload = {
            "model": self.model,
            "ask": f"Identify the supplied evidence for {subject}. The root cause is unverified. "
                   "Use only this observation, and return none if it is insufficient. " + json.dumps(candidate),
            "stream": False,
            "enable_tool_approval": True,
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "jammy_approved_finding", "strict": True,
                "schema": {"type": "object", "required": ["evidence_id"], "additionalProperties": False,
                           "properties": {"evidence_id": {"type": "string", "enum": [evidence_id, "none"]}}},
            }},
        }
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=12)
        try:
            connection.request("POST", "/api/chat", json.dumps(payload).encode(), {"Content-Type": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("HolmesGPT did not answer")
            body = response.read(65537)
            if len(body) > 65536:
                raise ValueError("HolmesGPT response exceeded its limit")
            analysis = json.loads(json.loads(body)["analysis"])
            if analysis == {"evidence_id": evidence_id}:
                return "confirmed"
            if analysis == {"evidence_id": "none"}:
                return "held"
            raise ValueError("HolmesGPT returned an unrecognized finding")
        finally:
            connection.close()


def investigate(probe, grafana, selector, standby=None, holmes=None):
    try:
        pending = grafana(probe["at"])
    except (OSError, TimeoutError, ValueError, TypeError, IndexError, KeyError, AttributeError):
        return {"state": "grafana_unavailable"}
    if pending != probe["pending"]:
        return {"state": "evidence_conflict", "pending": probe["pending"], "grafana_pending": pending}
    evidence = {"pending": pending, "evidence_id": EVIDENCE_ID}
    if holmes is not None:
        try:
            evidence["holmes_review"] = holmes(pending)
        except MODEL_ERRORS:
            evidence["holmes_review"] = "unavailable"
    return {**select_explanation(QUESTION, FACT, selector, standby), **evidence}


def select_explanation(question, fact, primary, standby):
    for path, select in (("primary", primary), ("standby", standby)):
        if select is None:
            continue
        try:
            selection = select(question, {"1": fact})
        except MODEL_ERRORS:
            continue
        if selection == {"ids": ["none"]}:
            return {"state": "model_held", "model_path": path}
        if selection == {"ids": ["1"]}:
            return {"state": "explained", "text": fact, "model_path": path}
    return {"state": "model_unavailable"}


def investigate_settlement(settlement_id, catalog, holmes, selector=None, standby=None):
    if settlement_id is None:
        return {"state": "settlement_uncreated"}
    try:
        seals = catalog(settlement_id)
    except CATALOG_ERRORS:
        return {"state": "catalog_unavailable"}
    result = {"state": "lineage_verified", "seal_count": seals, "evidence_id": SETTLEMENT_EVIDENCE_ID}
    if holmes is not None:
        try:
            result["holmes_review"] = holmes.settlement(seals)
        except MODEL_ERRORS:
            result["holmes_review"] = "unavailable"
    if selector is not None:
        result["explanation"] = select_explanation(SETTLEMENT_QUESTION, SETTLEMENT_FACT, selector, standby)
    return result


class InvestigationWorker:
    def __init__(self, store, grafana, selector, standby=None, holmes=None, catalog=None):
        self.store = store
        self.grafana = grafana
        self.selector = selector
        self.standby = standby
        self.holmes = holmes
        self.catalog = catalog
        self.stop = Event()
        self.thread = Thread(target=self.run, name="incident-investigation", daemon=True)

    def run(self):
        while not self.stop.is_set():
            try:
                queued = self.store.claim_investigation()
                if queued is not None:
                    key, probe = queued
                    if "settlement_id" in probe:
                        result = investigate_settlement(
                            probe["settlement_id"], self.catalog, self.holmes,
                            self.selector if probe.get("explain") else None, self.standby,
                        )
                    else:
                        result = investigate(probe, self.grafana, self.selector, self.standby, self.holmes)
                    self.store.finish_investigation(key, result)
                    continue
            except (OSError, sqlite3.Error):
                LOG.warning("Automatic investigation storage unavailable")
            self.stop.wait(1)


def display(result):
    states = {
        "queued": "자동 조사 대기 중입니다.",
        "grafana_unavailable": "Grafana 지표를 확인할 수 없어 설명을 보류했습니다.",
        "evidence_conflict": "관측 지표와 Grafana 지표가 달라 설명을 보류했습니다.",
        "model_unavailable": "지표를 확인했습니다. 모델 연결이 없어 설명을 보류했습니다.",
        "model_held": "지표를 확인했습니다. 모델이 근거를 선택하지 않아 설명을 보류했습니다.",
        "explained": FACT,
    }
    lines = [states[result["state"]]]
    if "evidence_id" in result:
        lines.append(f"같은 시각의 대기 건수 {result['pending']:g}건 · {result['evidence_id']}")
    holmes_states = {
        "confirmed": "HolmesGPT가 확인된 대기 근거를 인용했습니다.",
        "held": "HolmesGPT가 조사 결론을 보류했습니다.",
        "unavailable": "HolmesGPT 조사 연결을 확인하지 못했습니다.",
    }
    if result.get("holmes_review") in holmes_states:
        lines.append(holmes_states[result["holmes_review"]])
    return lines


def display_settlement(result):
    labels = {"queued": "정산 계보 조회 대기 중입니다.",
              "settlement_uncreated": "이 오류에서 확정된 정산 입력 ID가 없어 원본 조회를 보류했습니다.",
              "catalog_unavailable": "OpenMetadata 정산 원본 계보를 확인하지 못했습니다.",
              "lineage_verified": "OpenMetadata에서 같은 정산의 원본 봉인 연결을 확인했습니다."}
    lines = [labels[result["state"]]]
    if "seal_count" in result:
        lines.append(f"확인된 원본 봉인 {result['seal_count']}건 · {SETTLEMENT_EVIDENCE_ID}")
    reviews = {"confirmed": "HolmesGPT가 이 계보 근거를 인용했습니다.",
               "held": "HolmesGPT가 정산 조사 결론을 보류했습니다.",
               "unavailable": "HolmesGPT 정산 조사 연결을 확인하지 못했습니다."}
    if result.get("holmes_review") in reviews:
        lines.append(reviews[result["holmes_review"]])
    if (explanation := result.get("explanation")) is not None:
        notes = {"explained": "설명 모델이 확인된 봉인 연결 근거를 인용했습니다.",
                 "model_held": "설명 모델이 근거 선택을 보류했습니다.",
                 "model_unavailable": "설명 모델에 연결하지 못했습니다."}
        lines.append(notes[explanation["state"]])
    return lines
