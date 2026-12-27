from pathlib import Path


RECEIVER = Path(__file__).resolve().parents[1] / "hub/incident-receiver"


def test_investigation_falls_back_on_model_error_but_preserves_a_hold(monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from automatic_investigation import investigate

    probe = {"at": "2026-12-27T00:00:00Z", "pending": 42}
    calls = []

    def unavailable(question, facts):
        raise TimeoutError

    def standby(question, facts):
        calls.append(facts)
        return {"ids": ["1"]}

    recovered = investigate(probe, lambda at: 42, unavailable, standby)
    assert recovered["state"] == "explained" and recovered["model_path"] == "standby"
    assert len(calls) == 1
    held = investigate(probe, lambda at: 42, lambda question, facts: {"ids": ["none"]}, standby)
    assert held["state"] == "model_held" and held["model_path"] == "primary"
    conflict = investigate(probe, lambda at: 43, unavailable, standby)
    assert conflict["state"] == "evidence_conflict" and len(calls) == 1
