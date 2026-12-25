from datetime import datetime, timezone
from http.server import HTTPServer
import json
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest


RECEIVER = Path(__file__).resolve().parents[1] / "hub" / "incident-receiver"


def test_live_recovery_expires_but_recorded_evidence_remains_visible(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from recovery_view import read_progress, recovery_page

    now = datetime(2026, 12, 23, 4, 5, tzinfo=timezone.utc)
    path = tmp_path / "dr-progress.json"
    snapshot = {
        "mode": "live", "trial": "2026-12-22", "observed_at_utc": "2026-12-23T04:04:00Z",
        "recovery_verified": True,
        "steps": [{"step": "first_restored_a_device_ack", "state": "confirmed", "title": "첫 ACK"}],
        "durations_s": {"cut_to_b_lease": 404},
    }
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    live = read_progress(path, 4096, now=now)
    assert live["recovery_verified"] and not live["snapshot_stale"]
    page = recovery_page(live, now=now)
    assert "404.0초" in page
    assert 'class="wire verified-flow a-failback"' in page
    assert 'class="arch-flows"' in page
    assert "setTimeout(refreshRecovery, 10000)" in page
    assert 'http-equiv="refresh"' not in page

    snapshot["observed_at_utc"] = "2026-12-23T04:02:59Z"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    stale = read_progress(path, 4096, now=now)
    assert stale["snapshot_stale"] and not stale["recovery_verified"]
    page = recovery_page(stale, now=now)
    assert "갱신 지연" in page and "마지막 기록" in page and "404.0초" not in page
    assert 'class="wire verified-flow a-failback"' not in page
    assert '<strong>첫 ACK</strong>' in page

    snapshot["mode"] = "recorded_rehearsal"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    recorded = read_progress(path, 4096, now=now)
    page = recovery_page(recorded, now=now)
    assert "보존 리허설" in page and "13:02:59 KST" in page and "404.0초" in page


def test_recovery_page_starts_before_the_first_snapshot(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from incident_alert import Receiver, handler

    receiver = Receiver(tmp_path, dr_progress_file=tmp_path / "dr-progress.json")
    with HTTPServer(("127.0.0.1", 0), handler(receiver)) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            with urlopen(origin + "/ops/recovery", timeout=2) as response:
                assert response.status == 200
                page = response.read().decode()
                assert "기록 대기" in page
                assert "A 수신 중단" not in page
            with pytest.raises(HTTPError) as absent:
                urlopen(origin + "/ops/dr-progress", timeout=2)
            assert absent.value.code == 404
        finally:
            server.shutdown()
            thread.join()


def test_operator_timeline_lists_every_stage_even_without_a_matching_scenario(monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from recovery_view import recovery_page

    page = recovery_page({
        "mode": "recorded_rehearsal",
        "trial": "rehearsal",
        "steps": [
            {"step": "a_db_primary", "state": "confirmed", "title": "A DB 승격", "at": "2026-12-22T06:55:00Z"},
            {"step": "b1_settlement_readback", "state": "unverified", "title": "B1 정산 및 재실행 대조"},
        ],
    })
    assert "확인 1 / 2단계 · A DB 승격" in page
    assert "12/22 15:55:00 KST" in page
    assert "<strong>B1 정산 및 재실행 대조</strong>" in page


def test_operator_console_links_the_stage_window_and_labeled_incident(monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from recovery_view import recovery_page

    incident_id = "a" * 24
    page = recovery_page({
        "mode": "recorded_rehearsal", "trial": "2026-12-22",
        "steps": [
            {"step": "b_lease_acquired", "state": "confirmed", "at": "2026-12-22T06:23:29Z"},
            {"step": "b_to_a_replay", "state": "not_required"},
        ],
    }, grafana_url="http://grafana.internal:3000", incidents=[
        {"id": incident_id, "alertname": "TestAlert", "status": "hold"},
        {"id": "../private", "alertname": "Invalid"},
    ])
    assert 'id="architecture"' in page
    assert 'href="#step-b_lease_acquired"' in page
    assert '/d/jammy-dr-ha?from=' in page and '&amp;to=' in page
    assert f'href="/ops/incidents/{incident_id}/explain#incident-questions"' in page
    assert "판단 보류" in page and "대상 없음" in page and "../private" not in page
    assert 'http-equiv="refresh"' not in page



def test_recovery_archive_is_linked_without_marking_it_current(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RECEIVER))
    from incident_alert import Receiver, handler

    source = tmp_path / "dr-progress.json"
    archive = tmp_path / "dr-history"
    archive.mkdir()
    key = "b" * 32
    historical = {
        "mode": "live", "trial": "운영 회차 <검증>", "observed_at_utc": "2026-12-22T06:23:29Z",
        "recovery_verified": True,
        "steps": [{"step": "a_metering_interrupted", "state": "confirmed"}],
    }
    (archive / f"{key}.json").write_text(json.dumps(historical), encoding="utf-8")
    (archive / f'{"c" * 32}.json').write_text("broken", encoding="utf-8")
    source.write_text(json.dumps({**historical, "trial": "현재 관측", "steps": []}), encoding="utf-8")
    receiver = Receiver(tmp_path, dr_progress_file=source)
    with HTTPServer(("127.0.0.1", 0), handler(receiver)) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/ops/recovery"
            live = urlopen(url, timeout=2).read().decode()
            assert f'?run={key}#timeline' in live and "운영 회차 &lt;검증&gt;" in live
            assert 'class="break-mark' not in live
            page = urlopen(f"{url}?run={key}", timeout=2).read().decode()
            assert "보존 운영 회차" in page and 'class="break-mark' in page
            assert 'http-equiv="refresh"' not in page
            with pytest.raises(HTTPError) as error:
                urlopen(f"{url}?run={'c' * 32}", timeout=2)
            assert error.value.code == 404
        finally:
            server.shutdown()
            worker.join(2)
