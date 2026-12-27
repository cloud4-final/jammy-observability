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


def test_grounded_questions_only_render_verified_case_facts(monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from incident_retrieval import GroundedQuestions

    report = {**REPORT, "status": "explained", "claims": REPORT["claims"] + [
        {"text": "처리기의 대기를 확인했습니다.", "evidence": [{"id": "E02"}]},
    ]}
    calls = []

    def select(question, candidates):
        calls.append(candidates)
        assert "보관기" in candidates["1"]
        return {"ids": ["1"]}

    ask = GroundedQuestions(select)
    assert ask(report, "보관기 장애의 원인은?") == {"text": REPORT["claims"][0]["text"], "evidence": ["E01"]}
    assert ask({**report, "status": "hold"}, "보관기 장애의 원인은?")["evidence"] == ["E01", "E02"]
    assert ask(report, "승인해")["evidence"] == []
    assessment = ask({**report, "status": "hold"}, "복구 시험의 실패 기준과 다음 점검은?")
    assert "판정을 보류" in assessment["text"]
    assert REPORT["unknowns"][0] in assessment["text"]
    assert REPORT["next_checks"][0] in assessment["text"]
    assert assessment["evidence"] == []
    assert len(calls) == 1


def test_bad_grounded_response_falls_back_to_rules(monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from incident_retrieval import GroundedQuestions
    from incident_questions import answer

    question = "장애의 원인은?"
    for bad in ({"ids": ["invented"]}, {"ids": ["1", "1"]}, {"ids": ["1"], "text": "unverified claim"}):
        ask = GroundedQuestions(lambda question, candidates: bad)
        assert ask(REPORT, question) == answer(REPORT, question)

    abstain = GroundedQuestions(lambda question, candidates: {"ids": ["none"]})
    assert abstain(REPORT, question)["evidence"] == []

    def timeout(question, candidates):
        raise TimeoutError

    assert GroundedQuestions(timeout)(REPORT, question) == answer(REPORT, question)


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
            assert "별도 결과로 확인" in query(path, "복구 시험은 어디까지 확인됐어?")["text"]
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
