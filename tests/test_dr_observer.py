from datetime import datetime, timezone
import json
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[1] / "tools"


def test_stale_samples_preserve_audit_without_faking_freshness(monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS))
    from dr_observer import observe

    audit = {"run_id": "trial", "t0": "2026-12-22T06:00:00Z", "b_db_primary": None,
             "b_lease_acquired_at": "2026-12-22T06:06:44Z"}
    samples = [
        {"observed_at_utc": "2026-12-22T06:07:00Z",
         "signals": {"lease_active": [{"labels": {"site": "jammy-b"}, "value": "1"}]}},
        {"observed_at_utc": "2026-12-22T06:09:55Z",
         "signals": {"lease_active": {"error": "TimeoutError"}}},
    ]
    now = datetime(2026, 12, 22, 6, 10, tzinfo=timezone.utc)
    progress = observe(audit, samples, now, "live")
    assert progress["observed_at_utc"] == "2026-12-22T06:07:00+00:00"
    assert progress["durations_s"] == {"cut_to_b_lease": 404}
    assert not progress["recovery_verified"]
    assert len(progress["steps"]) == 9
    assert all(signal is None for signal in progress["signals"].values())
    assert observe(audit, [], now, "live")["observed_at_utc"] is None


def test_operator_publication_omits_internal_metrics(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(TOOLS))
    from dr_observer import publish

    captured = {}

    def run(args, **kwargs):
        captured["args"] = args
        captured["data"] = json.loads(kwargs["input"])

    monkeypatch.setattr("subprocess.run", run)
    publish({"trial": "trial", "signals": {"source": ["private labels"]}},
            "operator@jammy-obs", tmp_path / "known_hosts")
    assert captured["data"] == {"trial": "trial"}
    assert "StrictHostKeyChecking=yes" in captured["args"]
    assert "mv -f" in captured["args"][-1]
