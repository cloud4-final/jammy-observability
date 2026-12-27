"""Replay a B stall through the receiver and the official Grafana MCP binary."""

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hub/incident-receiver"))
from incident_alert import Receiver, handler
from incident_retrieval import GroundedQuestions, LocalEvidenceModel
from live_jetstream_stall import ALERT, CONSUMER, LOG_QUERY, QUERIES, SITE, STREAM


ALERT_TIME = datetime.now(timezone.utc).replace(microsecond=0)
EXPECTED = {"firing": 1, "pending": 42, "ack_floor_advance_5m": 0}
DATASOURCE = "jammy-replay-prometheus"
TOOL = "query_prometheus"


@contextmanager
def running_server(request_handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), request_handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def telemetry_handler(calls, grafana_value):
    class Telemetry(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def respond(self):
            url = urlsplit(self.path)
            args = parse_qs(url.query)
            if size := int(self.headers.get("Content-Length", "0")):
                body = self.rfile.read(size)
                if url.path == "/api/ds/query":
                    query = json.loads(body)["queries"][0]
                    calls.append((self.command, url.path, query["expr"]))
                    if query["datasource"]["uid"] == DATASOURCE and query["expr"] == QUERIES["pending"]:
                        if grafana_value is None:
                            self.send_json(403, {"message": "Replay datasource denied the request"})
                        else:
                            frame = {"schema": {"fields": [
                                {"name": "Time", "type": "time", "typeInfo": {"frame": "time.Time"}},
                                {"name": "Value", "type": "number", "typeInfo": {"frame": "float64"}},
                            ]},
                                     "data": {"values": [[int(ALERT_TIME.timestamp()) * 1000], [grafana_value]]}}
                            self.send_json(200, {"results": {query["refId"]: {"frames": [frame]}}})
                        return
                else:
                    args.update(parse_qs(body.decode()))
            calls.append((self.command, url.path, args.get("query", [None])[0]))
            if url.path == "/select/logsql/query" and args.get("query") == [LOG_QUERY]:
                row = {"_time": ALERT_TIME.isoformat(), "level": "error", "stream": STREAM, "consumer": CONSUMER}
                self.send(200, json.dumps(row).encode() + b"\n")
                return
            if url.path == f"/api/datasources/uid/{DATASOURCE}":
                self.send_json(200, {"id": 1, "uid": DATASOURCE, "name": "Replay", "type": "prometheus"})
                return
            if url.path.endswith("/api/v1/query"):
                value = next((EXPECTED.get(name, 0) for name, expr in QUERIES.items()
                              if args.get("query") == [expr]), None)
                if value is not None:
                    result = [{"metric": {}, "value": [int(ALERT_TIME.timestamp()), str(value)]}]
                    self.send_json(200, {"status": "success", "data": {"resultType": "vector", "result": result}})
                    return
            self.send_json(404, {"message": "Unknown replay request"})

        def send_json(self, status, data):
            self.send(status, json.dumps(data).encode())

        def send(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Telemetry


async def grafana_pending(binary, endpoint, at):
    process = await asyncio.create_subprocess_exec(
        str(binary.resolve()), "--disable-write", "--enabled-tools=prometheus", "--usage-stats=disabled",
        env={"GRAFANA_URL": endpoint}, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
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
        raise RuntimeError("Grafana MCP subprocess closed before answering")

    try:
        await send("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                  "clientInfo": {"name": "jammy-replay", "version": "1"}}, 1)
        await send("notifications/initialized", {})
        tools = await send("tools/list", {}, 2)
        assert TOOL in {tool["name"] for tool in tools["tools"]}
        result = await send("tools/call", {"name": TOOL, "arguments": {
            "datasourceUid": DATASOURCE, "expr": QUERIES["pending"], "queryType": "instant",
            "endTime": at,
        }}, 3)
        if result.get("isError"):
            return None, result.get("content", [])
        structured = result.get("structuredContent")
        if structured is None:
            structured = json.loads(result["content"][0]["text"])
        rows = structured["data"]
        assert len(rows) == 1
        return float(rows[0]["value"][1]), None
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


def replay(binary, scenario, grafana_value, model):
    calls = []
    selected = []

    def select(question, candidates):
        response = model(question, candidates) if model is not None else {"ids": ["1"]}
        selected.append(response)
        return response

    with TemporaryDirectory() as temp, running_server(telemetry_handler(calls, grafana_value)) as telemetry:
        directory = Path(temp)
        receiver = Receiver(directory, victorialogs=telemetry, victoriametrics=telemetry,
                            incident_db=directory / "incidents.db")
        event = {"status": "firing", "fingerprint": "428eaf92ddd3e924", "startsAt": ALERT_TIME.isoformat(),
                 "labels": {"alertname": ALERT, "site": SITE, "stream_name": STREAM, "consumer_name": CONSUMER}}
        with running_server(handler(receiver)) as receiver_url:
            request = Request(receiver_url + "/alerts", json.dumps({"version": "4", "alerts": [event]}).encode(),
                              {"Content-Type": "application/json"})
            with urlopen(request, timeout=5) as response:
                incident = json.load(response)["incidents"][0]["report"]
        observed = incident["observations"]["jetstream_stall"]
        assert observed["observed_symptom"] == "stall_condition_confirmed"
        assert observed["logs"]["sample_rows"] == 1
        assert "stall_cause_unverified" in incident["hold_reasons"]
        assert receiver.report(incident["id"])["id"] == incident["id"]
        pending, error = asyncio.run(asyncio.wait_for(grafana_pending(binary, telemetry, incident["last_checked_at"]), 12))
        grafana_calls = [c for c in calls if c[1] == "/api/ds/query" and c[2] == QUERIES["pending"]]
        assert grafana_calls, (error, [c[:2] for c in calls])
        assert pending == grafana_value, (pending, error)

    direct_pending = observed["metrics"]["pending"]["value"]
    assert direct_pending == EXPECTED["pending"]
    if pending == direct_pending:
        # This describes an independently corroborated symptom. Preserve the receiver's root-cause hold.
        evidence = {"claims": [{"text": f"검증된 대기 건수는 {int(pending)}건입니다.",
                                "evidence": [{"id": "MCP-PENDING"}]}]}
        explanation = GroundedQuestions(select)(evidence, "대기 건수의 관측 근거가 뭐야?")
        assert explanation["evidence"] == ["MCP-PENDING"] and selected == [{"ids": ["1"]}]
    else:
        explanation = None
        assert not selected
    return {"scenario": scenario, "incident_id": incident["id"],
            "fixture_log_rows": observed["logs"]["sample_rows"], "direct_pending": direct_pending,
            "mcp_pending": pending, "mcp_query_calls": len(grafana_calls),
            "selector": model.model if model is not None else "fixture",
            "selector_calls": len(selected), "explanation": explanation, "cause": "held"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-grafana", required=True, type=Path)
    parser.add_argument("--model-port", type=int, help="Approved loopback model port for synthetic evidence only")
    parser.add_argument("--model-name", help="Approved loopback model name")
    args = parser.parse_args()
    if (args.model_port is None) != (args.model_name is None):
        parser.error("Configure both the model port and the model name")
    model = LocalEvidenceModel(args.model_port, args.model_name) if args.model_port is not None else None
    scenarios = {"corroborated": 42, "grafana_denied": None, "inconsistent_samples": 43}
    results = [replay(args.mcp_grafana, name, value, model) for name, value in scenarios.items()]
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
