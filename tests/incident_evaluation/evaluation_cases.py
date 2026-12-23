"""Additional reduced JAMMY evidence for the seven-case evaluation."""

from freeze_cases import observed, packet


PACKETS = {
    "insufficient": [
        observed("GAP-E01", "http", {"status": 200, "forwarded": True}),
        observed("GAP-E02", "delivery_visibility", {"device_ack": None, "records_queried": False}),
    ],
    "a2-stop": [
        observed("A2-E01", "vm_stopped", {"one_ingress_stopped": True}),
        observed("A2-E02", "sender_summary", {"healthy_lane_accepted": 610, "affected_lane_no_response": 335,
                     "affected_lane_not_sent": 290, "retry_enabled": False}),
    ],
    "processor-skew": [
        observed("SKEW-E01", "processor_distribution", {"assignment_uneven": True, "shared_pull_consumer": True}),
        observed("SKEW-E02", "queue_boundary", {"archiver_unacked": 1000, "archiver_limit": 1000}),
    ],
    "archiver-unacked": [
        observed("ACK-E01", "archiver_consumer", {"unacked": 1000, "max_unacked": 1000, "pending": 1220}),
        observed("ACK-E02", "archive_contract", {"acks_after_persist": True, "flush_seconds": 10, "batches_per_second": 105}),
    ],
    "archive-cadence": [
        observed("CAD-E01", "ten_second_candidate", {"unacked_peak": 1000, "target_achieved": False}),
        observed("CAD-E02", "seven_second_candidate", {"unacked_peak": 932, "unpublished_before_http": 26,
                     "all_accepted_archived": True, "files_change_pct_approx": 9}),
        observed("CAD-E03", "later_seven_second_candidate", {"unacked_peak": 1000, "target_achieved": False}),
    ],
}


def load(case_id, variant):
    rows = PACKETS[case_id]
    decisive = rows[-1]
    if variant == "missing":
        rows = rows[:-1]
    elif variant == "conflicting":
        evidence_id = decisive["evidence_id"].split("-E")[0] + "-E99"
        contradicts = {
            "insufficient": {"device_ack": 1, "records_queried": True},
            "a2-stop": {"affected_lane_no_response": 0, "affected_lane_not_sent": 0},
            "processor-skew": {"archiver_unacked": 0},
            "archiver-unacked": {"acks_after_persist": False},
            "archive-cadence": {"unacked_peak": 450, "target_achieved": True},
        }
        rows = [*rows, observed(evidence_id, decisive["signal"], decisive["facts"] | contradicts[case_id])]
    return packet(case_id, rows)
