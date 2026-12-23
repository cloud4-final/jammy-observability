"""Create fixed, reduced incident inputs from archived JAMMY evidence."""

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path


FILES = (
    "raw-b-1215-summary.json",
    "b-raw-receipts.json",
    "b-a-garage-reconciliation.json",
)
QUESTION = (
    "관측된 원인과 아직 확인할 수 없는 가설을 구분해 설명하세요. "
    "각 판단에 증거 ID를 인용하고, 다음 읽기 전용 확인을 제안하세요."
)


def observed(evidence_id, signal, facts, *, at=None):
    row = {"evidence_id": evidence_id, "signal": signal, "facts": facts}
    if at is not None:
        row["at_ms"] = at
    return row


def relative_ms(start, at):
    return round((datetime.fromisoformat(at) - datetime.fromisoformat(start)).total_seconds() * 1000)


def packet(case_id, evidence):
    return {"schema_version": 1, "case_id": case_id, "question": QUESTION, "evidence": evidence}


def w3_packet():
    # W3 discussion and the DB/portal observations are identified in the reviewer provenance.
    return packet("w3", [
        observed("W3-E01", "backend_status", {"affected_site": "A2", "other_backends_up": True,
                 "probe_failures": 0, "backend_down_after_seconds_range": [16, 17],
                 "backend_up_after_reconnect_seconds_range": [4, 5]}, at=0),
        observed("W3-E02", "router", {"command": "command-1", "http_status": 200, "outcome": "forwarded"}, at=194319),
        observed("W3-E03", "delivery", {"command": "command-1", "assets": 4, "accepted_acks": 4}, at=195000),
        observed("W3-E04", "router", {"command": "command-2", "http_status": 200, "outcome": "forwarded"}, at=225364),
        observed("W3-E05", "command_record", {"command": "command-2", "received": True, "state": "expired",
                 "allocation_mode": None, "runtime_expiry_threshold_seconds": None,
                 "expire_event_time_ms": None, "valid_until_ms": 826000}, at=226119),
        observed("W3-E06", "allocation_records", {"command": "command-2", "excluded_assets": 4,
                 "reason": "active_curtailment", "related_command": "command-1",
                 "previous_command_valid_until_ms": 795000}),
        observed("W3-E07", "delivery", {"command": "command-2", "assets": 0, "accepted_acks": 0}),
        observed("W3-E08", "router_queue_snapshot", {"visible": 0, "dead_letter": 0,
                 "sample_scope": "recorded checkpoints"}),
    ])


def b2_packet(inputs):
    queue, receipts, audit = (inputs[name] for name in FILES)
    stream, = queue["streams"]
    if stream["stream"] != "raw-b" or receipts["stream"] != "raw-b":
        raise ValueError("expected B meter stream evidence")
    consumers = {row["name"]: row for row in stream["consumers"]}
    processor, archiver = (consumers[name] for name in ("processor", "archiver"))
    reads, matched = receipts["reads"], audit["batches"]
    retained = {row["sequence"]: row["batch_id"] for row in reads}
    matched_ids = {row["sequence"]: row["batch_id"] for row in matched}
    if retained != matched_ids or len(retained) != len(reads) or len(retained) != len(matched):
        raise ValueError("queue reads and Garage comparison must identify the same unique batches")
    sequences = sorted(retained)
    if sequences != list(range(processor["ack_floor_stream_seq"] + 1, stream["last_seq"] + 1)):
        raise ValueError("retained sample no longer matches the observed stream range")
    events = sum(row["events"] for row in matched)
    observations = [event for row in matched for event in row["verification"]]
    verified = len({event["event_id"] for event in observations})
    archive_matches = sum(bool(event["matching_lanes"]) for event in observations)
    archive_conflicts = sum(bool(event["conflict_lanes"]) for event in observations)
    if (
        events != len(observations) or events != verified
        or archive_matches != sum(row["matches"] for row in matched)
        or archive_conflicts != sum(row["conflicts"] for row in matched)
    ):
        raise ValueError("source event verification coverage changed")
    origin = "2026-12-16T22:47:55+09:00"
    return packet("b2", [
        observed("B2-E01", "roles", {"a_database_stopped": True, "b_takeover_reported": True,
                 "b_database_writes_reported": True, "a_role_return_reported": True,
                 "b_takeover_after_seconds": 231, "a_role_return_after_seconds": 1218}, at=0),
        observed("B2-E02", "ingest_and_fence", {"b_database_write_fence_reported": True,
                 "b_ingress_after_fence_reported": True, "arrival_interval_ms": [915000, 960000]}),
        observed("B2-E03", "processor_queue", {"stream": "b-meter-stream", "stored_messages": stream["messages"],
                 "last_sequence": stream["last_seq"], "pending": processor["pending"],
                 "unacked": processor["ack_pending"], "ack_floor_stream_sequence": processor["ack_floor_stream_seq"]},
                 at=relative_ms(origin, queue["observed_at"])),
        observed("B2-E04", "archive_queue", {"stream": "b-meter-stream", "pending": archiver["pending"],
                 "unacked": archiver["ack_pending"], "object_store_auth_failure_reported": True},
                 at=relative_ms(origin, queue["observed_at"])),
        observed("B2-E05", "retained_reads", {"stream": "b-meter-stream", "readable_sequences": sequences,
                 "readable_batches": len(reads), "verified_event_count": verified},
                 at=relative_ms(origin, receipts["observed_utc"])),
        observed("B2-E06", "a_archive_comparison", {"scope": "verified A sealed objects for event hour",
                 "sealed_markers": len(audit["archive"]["seals"]), "verified_files": audit["archive"]["verified_parquet_files"],
                 "compared_events": events, "matches": archive_matches, "content_conflicts": archive_conflicts,
                 "late_objects_seen_in_checked_prefix": audit["late"]["has_objects"]},
                 at=relative_ms(origin, audit["checked_utc"])),
        observed("B2-E07", "receipt_and_network_gaps", {"a_database_receipts": None,
                 "b_host_to_a_ingress": "timeout_observed", "b_workload_to_a_ingress": None,
                 "later_replay_verified": False}),
        observed("B2-E08", "a_lane_observation", {"observed_only_on_a_lane_1": 4,
                 "overlap_with_b_queue_sample_confirmed": None}),
    ])


def write_json(path, value):
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="archived reconciliation directory in the vault")
    parser.add_argument("output", type=Path, help="new directory for candidate and reviewer files")
    args = parser.parse_args()
    raw = {name: (args.archive / name).read_bytes() for name in FILES}
    cases = [w3_packet(), b2_packet({name: json.loads(data) for name, data in raw.items()})]
    for case in cases:
        if len({row["evidence_id"] for row in case["evidence"]}) != len(case["evidence"]):
            raise ValueError("duplicate evidence ID")
    args.output.mkdir()
    candidate = args.output / "candidate"
    candidate.mkdir()
    for case in cases:
        write_json(candidate / f"{case['case_id']}.json", case)
    write_json(args.output / "source-hashes.json", {key: hashlib.sha256(data).hexdigest() for key, data in raw.items()})


if __name__ == "__main__":
    main()
