from http.server import HTTPServer
import io
import json
from pathlib import Path
import subprocess
from threading import Thread
from urllib.request import Request, urlopen

import yaml


HUB = Path(__file__).resolve().parents[1] / "hub"


def test_raw_b_stall_route_keeps_normal_alert_delivery(tmp_path):
    alertmanager = HUB / "alertmanager"
    baseline = alertmanager / "alertmanager.yml"
    candidate = tmp_path / "alertmanager.yml"
    subprocess.run(
        ["patch", "-s", "-F", "0", "-o", str(candidate), str(baseline),
         str(alertmanager / "raw-b-incident-routing.patch")],
        check=True, capture_output=True,
    )
    previous = yaml.safe_load(baseline.read_text())
    config = yaml.safe_load(candidate.read_text())
    routes = config["route"]["routes"]
    route = next(route for route in routes if route["receiver"] == "jammy-incident-raw-b")
    assert set(route["matchers"]) == {
        "alertname = JetStreamRawBStalled",
        "site = jammy-b",
        "stream_name = raw-b",
        "consumer_name = processor",
    }
    assert route["continue"] is True
    assert routes.index(route) < next(index for index, route in enumerate(routes) if "routes" in route)
    webhook = next(entry for entry in config["receivers"] if entry["name"] == route["receiver"])
    assert webhook["webhook_configs"] == [
        {"url": "http://127.0.0.1:18087/alerts", "send_resolved": False, "max_alerts": 1},
    ]
    routes.remove(route)
    config["receivers"].remove(webhook)
    assert config == previous


def test_current_raw_b_rule_is_explained_and_duplicate_notification_is_suppressed(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(HUB / "incident-receiver"))
    from incident_alert import Receiver, handler
    from slack_delivery import SlackWebhook

    sent = []

    class Response(io.BytesIO):
        status = 200

    def post(request, timeout):
        sent.append(json.loads(request.data))
        return Response(b"ok")

    test_webhook = tmp_path / "fake-webhook.txt"
    test_webhook.write_text("https://hooks.slack.com/services/T1/B1/test", encoding="utf-8")
    receiver = Receiver(
        tmp_path, slack=SlackWebhook(test_webhook, post=post),
        incident_db=tmp_path / "incidents.db", b_stall_slack=True,
    )
    alert = {
        "status": "firing",
        "labels": {
            "alertname": "JetStreamRawBStalled", "site": "jammy-b",
            "stream_name": "raw-b", "consumer_name": "processor",
        },
        "fingerprint": "1234567890abcdef",
        "startsAt": "2026-12-22T06:20:00Z",
    }
    with HTTPServer(("127.0.0.1", 0), handler(receiver)) as server:
        service = Thread(target=server.serve_forever)
        service.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/alerts"
            payload = json.dumps({"version": "4", "alerts": [alert]}).encode()
            reports = []
            for _ in range(2):
                request = Request(endpoint, data=payload, headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=2) as response:
                    assert response.status == 200
                    reports.append(json.load(response)["incidents"][0])
        finally:
            server.shutdown()
            service.join()
    assert reports[0]["report"]["id"] == reports[1]["report"]["id"]
    assert reports[0]["slack_delivery"] == "delivered"
    assert reports[1]["slack_delivery"] == "already_delivered"
    assert len(sent) == 1
