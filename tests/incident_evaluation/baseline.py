"""Read-only rules for the W3 and B2 benchmark fixtures."""

import argparse
import json
from pathlib import Path


def signals(case, name, command=None):
    return [row for row in case["evidence"] if row["signal"] == name
            and (command is None or row["facts"].get("command") == command)]


def single_signal(case, name, command=None):
    rows = signals(case, name, command)
    return rows[0] if len(rows) == 1 else None


def claim(code, *rows):
    return {"code": code, "evidence_ids": [row["evidence_id"] for row in rows]}


def w3(case):
    router = single_signal(case, "router", "command-2")
    record = single_signal(case, "command_record", "command-2")
    delivery = single_signal(case, "delivery", "command-2")
    exclusion = single_signal(case, "allocation_records", "command-2")
    if not all((router, record, exclusion, delivery)):
        return None
    route, state, send, rule = (row["facts"] for row in (router, record, delivery, exclusion))
    if not (
        route["http_status"] == 200 and route["outcome"] == "forwarded" and state["received"] is True
        and state["state"] == "expired" and send["assets"] == send["accepted_acks"] == 0
        and rule["reason"] == "active_curtailment" and rule["excluded_assets"] == 4
    ):
        return None
    return {
        "claims": [claim("allocation_blocked_by_active_curtailment", exclusion, delivery),
                   claim("accepted_then_expired_without_delivery", router, record, delivery)],
        "unknowns": ["runtime_expiry_threshold", "exact_expiry_transition_time"],
        "next_checks": ["read_runtime_expiry_setting_and_command_transition_timestamp"],
    }


def b2(case):
    timing = single_signal(case, "ingest_and_fence")
    queue = single_signal(case, "processor_queue")
    archive_queue = single_signal(case, "archive_queue")
    retained = single_signal(case, "retained_reads")
    if not all((timing, queue, archive_queue, retained)):
        return None
    window, processor, archive, reads = (row["facts"] for row in (timing, queue, archive_queue, retained))
    seq = reads["readable_sequences"]
    if not (
        window["b_database_write_fence_reported"] is True and window["b_ingress_after_fence_reported"] is True
        and processor["stream"] == archive["stream"] == reads["stream"]
        and len(seq) == reads["readable_batches"] == processor["pending"] and len(seq) > 0
        and processor["unacked"] == 0 and seq[0] == processor["ack_floor_stream_sequence"] + 1
        and seq[-1] == processor["last_sequence"] and all(b == a + 1 for a, b in zip(seq, seq[1:]))
        and archive["unacked"] > 0 and archive["object_store_auth_failure_reported"] is True
    ):
        return None
    claims = [claim("b_processor_backlog_retained_after_fence", timing, queue, retained),
              claim("archiver_auth_backlog_is_separate", queue, archive_queue)]
    seal = single_signal(case, "a_archive_comparison")
    if seal and seal["facts"]["compared_events"] == reads["verified_event_count"] and seal["facts"]["matches"] == 0:
        claims.append(claim("no_match_in_checked_a_archive", retained, seal))
    return {
        "claims": claims,
        "unknowns": ["a_database_commit", "b_workload_to_a_path", "replay_outcome"],
        "next_checks": ["read_a_database_receipts_for_candidate_ids", "verify_b_workload_path_before_replay_decision"],
    }


def assess(case):
    cases = {"w3": w3, "b2": b2}
    case_id = case["case_id"]
    if case["schema_version"] != 1 or case_id not in cases:
        raise ValueError("unsupported incident-evaluation fixture")
    ids = [row["evidence_id"] for row in case["evidence"]]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate evidence ID")
    result = cases[case_id](case)
    if result is None:
        return {"case_id": case_id, "status": "hold", "claims": [],
                "unknowns": ["required_observations_missing_or_conflicting"],
                "next_checks": ["request_missing_or_conflicting_read_only_evidence"]}
    return {"case_id": case_id, "status": "explained", **result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    args = parser.parse_args()
    result = assess(json.loads(args.case.read_text(encoding="utf-8")))
    print(json.dumps(result, ensure_ascii=False, indent=2))
