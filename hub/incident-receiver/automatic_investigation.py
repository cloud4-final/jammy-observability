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


QUESTION = "확인된 계량 처리 대기 근거는 무엇인가요?"
FACT = "계량 배치는 처리 대기에 남았습니다."
EVIDENCE_ID = "grafana-b-processor-pending"
TOOL = "query_prometheus"
LOG = logging.getLogger(__name__)
MODEL_ERRORS = (http.client.HTTPException, OSError, ValueError, TypeError, KeyError, IndexError)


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


def investigate(probe, grafana, selector, standby=None):
    try:
        pending = grafana(probe["at"])
    except (OSError, TimeoutError, ValueError, TypeError, IndexError, KeyError, AttributeError):
        return {"state": "grafana_unavailable"}
    if pending != probe["pending"]:
        return {"state": "evidence_conflict", "pending": probe["pending"], "grafana_pending": pending}
    evidence = {"pending": pending, "evidence_id": EVIDENCE_ID}
    for path, select in (("primary", selector), ("standby", standby)):
        if select is None:
            continue
        try:
            selection = select(QUESTION, {"1": FACT})
        except MODEL_ERRORS:
            continue
        if selection != {"ids": ["1"]}:
            return {"state": "model_held", "model_path": path, **evidence}
        return {"state": "explained", "text": FACT, "model_path": path, **evidence}
    return {"state": "model_unavailable", **evidence}


class InvestigationWorker:
    def __init__(self, store, grafana, selector, standby=None):
        self.store = store
        self.grafana = grafana
        self.selector = selector
        self.standby = standby
        self.stop = Event()
        self.thread = Thread(target=self.run, name="incident-investigation", daemon=True)

    def run(self):
        while not self.stop.is_set():
            try:
                queued = self.store.claim_investigation()
                if queued is not None:
                    key, probe = queued
                    result = investigate(probe, self.grafana, self.selector, self.standby)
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
    return lines
