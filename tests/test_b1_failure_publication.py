import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import secrets
from threading import Thread


RECEIVER = Path(__file__).resolve().parents[1] / "hub/incident-receiver"


def test_b1_failure_requires_publisher_and_queues_one_verified_id(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from b1_failure import MEDIA_TYPE
    from incident_alert import Receiver, handler

    credential = secrets.token_urlsafe(32)
    token_file = tmp_path / "publisher"
    token_file.write_text(credential)
    receiver = Receiver(tmp_path, incident_db=tmp_path / "incidents.sqlite", automatic_investigation=True,
                        settlement_investigation=True, b1_publisher_token=token_file)
    event = {"run_id": "manual__2026-12-27T11:00:00+00:00", "task_id": "write_result", "try_number": 3,
             "error_code": "stored_result_conflict", "settlement_id": "sha256:" + "a" * 64,
             "occurred_at": "2026-12-27T11:01:00+00:00"}
    with ThreadingHTTPServer(("127.0.0.1", 0), handler(receiver)) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def send(method, url, body=None, token=""):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
            try:
                connection.request(method, url, body, {"Content-Type": MEDIA_TYPE, "Authorization": "Bearer " + token})
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()

        try:
            body = json.dumps(event)
            assert send("POST", "/alerts", body)[0] == 403
            assert receiver.store.claim_investigation() is None
            code, data = send("POST", "/alerts", body, credential)
            assert code == 202
            incident = json.loads(data)["id"]
            assert send("POST", "/alerts", body, credential) == (code, data)
            assert receiver.store.claim_investigation() == (
                f"settlement:{incident}", {"settlement_id": event["settlement_id"], "explain": True})
            assert receiver.store.claim_investigation() is None
            assert send("GET", f"/incidents/{incident}")[0] == 404
            assert send("GET", f"/ops/incidents/{incident}")[0] == 200
            body = json.dumps(dict(event, task_id="reconcile_window"))
            assert send("POST", "/alerts", body, credential)[0] == 400
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_settlement_model_falls_back_on_error_and_not_explicit_hold(monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from automatic_investigation import investigate_settlement

    calls = []

    def unavailable(question, facts):
        raise TimeoutError

    def gemma(question, facts):
        calls.append(facts)
        return {"ids": ["1"]}

    identifier = "sha256:" + "b" * 64
    selected = investigate_settlement(identifier, lambda key: 2, None, unavailable, gemma)
    assert selected["explanation"]["model_path"] == "standby" and len(calls) == 1
    held = investigate_settlement(identifier, lambda key: 2, None, lambda *_: {"ids": ["none"]}, gemma)
    assert held["explanation"] == {"state": "model_held", "model_path": "primary"}
    assert investigate_settlement(None, lambda key: 2, None, unavailable, gemma) == {"state": "settlement_uncreated"}
    assert len(calls) == 1
