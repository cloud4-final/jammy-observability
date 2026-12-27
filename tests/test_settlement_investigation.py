import base64
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread


RECEIVER = Path(__file__).resolve().parents[1] / "hub/incident-receiver"
SETTLEMENT_ID = "sha256:" + "a" * 64
ROOT = "jammy_settlement_lineage.settlement_" + "a" * 64
SEAL = {"fromFQN": "jammy_settlement_lineage.seal_" + "b" * 32,
        "toFQN": ROOT, "source": "OpenLineage"}


def test_catalog_matches_the_requested_settlement_and_rejects_duplicate_seals(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from automatic_investigation import investigate_settlement
    from settlement_investigation import OpenMetadataLineage

    calls = []
    upstream = [SEAL]

    class Catalog(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, payload, self.headers.get("Authorization")))
            if self.path == "/api/v1/users/login":
                response = {"accessToken": "test-session"}
            else:
                content = {"root": ROOT, "upstream": upstream}
                response = {"id": 1, "result": {"content": [{"text": json.dumps(content)}]}}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    class Holmes:
        def settlement(self, count):
            calls.append(count)
            return "confirmed"

    password = tmp_path / "reader-password"
    fixture_bytes = b"fixture for catalog authentication"
    password.write_bytes(fixture_bytes + b"\n")
    with HTTPServer(("127.0.0.1", 0), Catalog) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            catalog = OpenMetadataLineage(server.server_port, "reader@example.invalid", password)
            result = investigate_settlement(SETTLEMENT_ID, catalog, Holmes())
            assert result == {"state": "lineage_verified", "seal_count": 1, "holmes_review": "confirmed",
                              "evidence_id": "openmetadata-settlement-upstream-seals"}
            assert calls[:3] == [
                ("/api/v1/users/login", {"email": "reader@example.invalid",
                                        "password": base64.b64encode(fixture_bytes).decode()}, None),
                ("/mcp", {"id": 1, "jsonrpc": "2.0", "method": "tools/call", "params": {
                    "name": "get_entity_lineage", "arguments": {"entityType": "container", "fqn": ROOT,
                                                                "upstreamDepth": 1, "downstreamDepth": 0}}},
                 "Bearer test-session"),
                1,
            ]
            upstream[:] = [SEAL, SEAL]
            assert investigate_settlement(SETTLEMENT_ID, catalog, Holmes()) == {"state": "catalog_unavailable"}
            assert len(calls) == 5
        finally:
            server.shutdown()
            worker.join(timeout=2)


def test_receiver_requires_the_exact_trusted_incident_link(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from incident_alert import Receiver, alert_identity, report_page

    receiver = Receiver(tmp_path, incident_db=tmp_path / "incidents.sqlite",
                        automatic_investigation=True, settlement_investigation=True)
    alert = {"status": "firing", "fingerprint": "1" * 16, "startsAt": "2026-12-27T00:00:00Z",
             "labels": {"alertname": "JammySealCheck", "site": "b1", "settlement_id": SETTLEMENT_ID}}
    payload = {"version": "4", "alerts": [alert]}
    incident = alert_identity(alert)
    key = f"settlement:{incident['id']}"
    receiver.ingest(payload)
    assert receiver.store.claim_investigation() is None
    links = tmp_path / "settlement-links"
    links.mkdir()
    source = links / (incident["id"] + ".json")
    reference = {"incident": dict(incident, site="b"), "source": "b1-settlement", "reason": "seal",
                 "settlement_id": SETTLEMENT_ID}
    source.write_text(json.dumps(reference))
    receiver.ingest(payload)
    assert receiver.store.claim_investigation() is None
    source.write_text(json.dumps(dict(reference, incident=incident)))
    report = receiver.ingest(payload)[0]["report"]
    assert receiver.store.claim_investigation() == (key, {"settlement_id": SETTLEMENT_ID})
    result = {"state": "lineage_verified", "seal_count": 1, "holmes_review": "confirmed"}
    receiver.store.finish_investigation(key, result)
    receiver.ingest(payload)
    assert receiver.store.claim_investigation() is None
    assert receiver.store.investigation(key) == result
    assert "확인된 원본 봉인 1건" in report_page(dict(report, settlement_investigation=result))
