from http.server import HTTPServer
import json
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest


RECEIVER = Path(__file__).resolve().parents[1] / "hub" / "incident-receiver"
INCIDENT = "a" * 24
REPORT = {
    "claims": [{"text": "보관기의 저장소 인증을 확인했습니다.", "evidence": [{"id": "E01"}]}],
    "next_checks": ["보관기와 처리기의 대기열을 각각 확인합니다."],
    "unknowns": ["재처리 결과는 미확인입니다."],
}


def test_operator_question_routes_reads_to_existing_evidence(monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from incident_alert import handler

    receiver = SimpleNamespace(report=lambda identifier: REPORT if identifier == INCIDENT else None)
    with HTTPServer(("127.0.0.1", 0), handler(receiver)) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"

        def query(path, question):
            body = json.dumps({"question": question}).encode()
            request = Request(origin + path, data=body, headers={"Content-Type": "application/json"})
            with urlopen(request, timeout=2) as response:
                return json.load(response)

        try:
            path = f"/ops/incidents/{INCIDENT}/question"
            assert query(path, "장애의 근거는?")["evidence"] == ["E01"]
            assert query(path, "다음 점검은?")["text"] == REPORT["next_checks"][0]
            assert query(path, "전환해 주세요")["evidence"] == []
            with pytest.raises(HTTPError) as public:
                query(path.removeprefix("/ops"), "근거는?")
            assert public.value.code == 404
            with pytest.raises(HTTPError) as too_long:
                query(path, "가" * 181)
            assert too_long.value.code == 400
        finally:
            server.shutdown()
            thread.join()
