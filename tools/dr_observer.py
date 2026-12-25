"""Render DR observations and operator evidence for the existing recovery view."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import time


SIGNALS = (
    "lease_active", "replica_role", "accepted_rows_per_min", "raw_b_pending", "raw_b_ack_pending",
)
STEPS = {
    "a_metering_interrupted": "A 거점 차단",
    "b_lease_acquired": "B lease 인수",
    "b_db_primary": "B DB 승격",
    "b_metering_during_a_outage": "B 첫 계량 저장",
    "new_b_commands": "B 신규 지시 설비 ACK",
    "a_db_primary": "A DB 승격",
    "first_restored_a_device_ack": "A 복귀 지시 설비 ACK",
    "b_to_a_replay": "B→A 재주입 판정",
    "b1_settlement_readback": "B1 정산 및 재실행 대조",
}
AUDIT_MARKERS = {
    "a_metering_interrupted": "t0",
    "b_lease_acquired": "b_lease_acquired_at",
    "b_db_primary": "b_promoted_at",
    "b_metering_during_a_outage": "b_first_stored_at",
    "a_db_primary": "a_promoted_at",
    "first_restored_a_device_ack": "a_first_ack_at",
}


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("UTC datetime with offset required")
    return result.astimezone(timezone.utc)


def latest_sample(samples, as_of):
    latest = last_observed = None
    for row in samples:
        at = timestamp(row["observed_at_utc"])
        if at > as_of:
            continue
        signals = row["signals"]
        if latest is None or at > latest[0]:
            latest = (at, signals)
        if any(isinstance(signals.get(name), list) and signals[name] for name in SIGNALS):
            if last_observed is None or at > last_observed:
                last_observed = at
    return latest, last_observed


def signal_state(latest, as_of):
    if not latest or (as_of - latest[0]).total_seconds() > 120:
        return dict.fromkeys(SIGNALS)
    return {name: value if isinstance(value := latest[1].get(name), list) and value else None
            for name in SIGNALS}


def observe(audit, samples, as_of, mode):
    start = timestamp(audit["t0"])
    sample_window = [row for row in samples if timestamp(row["observed_at_utc"]) >= start]
    latest, last_observed = latest_sample(sample_window, as_of)
    signals = signal_state(latest, as_of)
    evidence_time = as_of
    if mode == "live":
        evidence_time = last_observed
    steps = {key: {"step": key, "title": title, "state": "unverified"} for key, title in STEPS.items()}

    def confirm(key, value):
        if value and start <= timestamp(value) <= as_of:
            steps[key].update(state="confirmed", at=timestamp(value).isoformat())

    for key, field in AUDIT_MARKERS.items():
        confirm(key, audit.get(field))

    # Raw counters can show progress, but cannot prove the first stored meter row or a device ACK.
    if not audit.get("b_lease_acquired_at"):
        holder = signals["lease_active"]
        if holder and {point.get("labels", {}).get("site") for point in holder if str(point.get("value")) in {"1", "1.0"}} == {"jammy-b"}:
            steps["b_lease_acquired"]["state"] = "in_progress"
    confirm("new_b_commands", audit.get("b_first_new_ack_at"))
    if audit.get("replay_decision") in {"not_needed_b_sealed", "b1_verified_after_replay"}:
        confirm("b_to_a_replay", audit.get("replay_checked_at"))
    repeat_rows = audit.get("repeat_inserted_rows")
    if audit.get("settlement_verified") is True and type(repeat_rows) is int and repeat_rows == 0:
        confirm("b1_settlement_readback", audit.get("settlement_verified_at"))

    durations = {}
    if steps["b_lease_acquired"]["state"] == "confirmed":
        durations["cut_to_b_lease"] = (timestamp(steps["b_lease_acquired"]["at"]) - start).total_seconds()
    if audit.get("a_link_restored_at") and steps["a_db_primary"]["state"] == "confirmed":
        reopened = timestamp(audit["a_link_restored_at"])
        promotion = timestamp(steps["a_db_primary"]["at"])
        if start <= reopened <= promotion:
            durations["a_link_restore_to_promotion"] = (promotion - reopened).total_seconds()

    pending = [key for key, step in steps.items() if step["state"] != "confirmed"]
    return {"schema_version": 2, "trial": audit["run_id"], "mode": mode,
            "observed_at_utc": evidence_time.isoformat() if evidence_time else None, "recovery_verified": not pending,
            "incomplete_steps": pending, "steps": list(steps.values()), "durations_s": durations,
            "signals": signals}


def read_samples(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.endswith("\n") and line.strip():
                yield json.loads(line)


PUBLISH_COMMAND = """
set -eu
archive_id=${archive_id:-}
directory=/opt/jammy-obs/data/incident-evidence
file=$(mktemp "$directory/.dr-progress.XXXXXXXX")
archive=""
trap 'rm -f -- "$file" ${archive:+"$archive"}' EXIT
cat > "$file"
chgrp jammyobs "$file"
chmod 0640 "$file"
if [ -n "$archive_id" ]; then
    history="$directory/dr-history"
    mkdir -p -m 2770 "$history"
    archive=$(mktemp "$history/.dr-run.XXXXXXXX")
    cp -- "$file" "$archive"
    chgrp jammyobs "$archive"
    chmod 0640 "$archive"
    mv -f -- "$archive" "$history/$archive_id.json"
fi
mv -f -- "$file" "$directory/dr-progress.json"
"""


def publish(report, target, known_hosts):
    # Do not copy metric labels or internal query payloads into the operator viewer.
    data = {key: value for key, value in report.items() if key != "signals"}
    archive_id = ""
    if any(step["state"] == "confirmed" for step in data.get("steps", [])):
        identity = (data["mode"], data["trial"])
        archive_id = sha256(json.dumps(identity).encode()).hexdigest()[:32]
    subprocess.run([
        "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=5", "-o", "HostKeyAlias=jammy-obs",
        "-o", f'UserKnownHostsFile="{known_hosts}"', target, f"archive_id={archive_id}\n{PUBLISH_COMMAND}",
    ], input=json.dumps(data, ensure_ascii=False), text=True, check=True, timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit", type=Path, help="Approved evidence from the same DR run")
    parser.add_argument("samples", type=Path, help="watch-dr-metrics.py JSONL output")
    parser.add_argument("--as-of", help="Replay in UTC at the given observation time")
    parser.add_argument("--publish-ssh", metavar="USER@jammy-obs", help="Publish to the existing operator receiver")
    parser.add_argument("--known-hosts", type=Path, help="Team-verified jammy-obs host key file")
    parser.add_argument("--watch", action="store_true", help="Refresh during an approved rehearsal until interrupted")
    args = parser.parse_args()
    if args.publish_ssh and (
        not args.known_hosts or not args.known_hosts.is_file()
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*@jammy-obs", args.publish_ssh)
    ):
        parser.error("--publish-ssh requires a user on jammy-obs and a verified --known-hosts file")
    if args.watch and (args.as_of or not args.publish_ssh):
        parser.error("--watch requires live publication to the existing receiver")
    while True:
        try:
            audit = json.loads(args.audit.read_text(encoding="utf-8"))
            as_of = timestamp(args.as_of) if args.as_of else datetime.now(timezone.utc)
            mode = "recorded_rehearsal" if args.as_of else "live"
            report = observe(audit, read_samples(args.samples), as_of, mode)
            if args.publish_ssh:
                publish(report, args.publish_ssh, args.known_hosts.resolve())
            else:
                print(json.dumps(report, ensure_ascii=False, indent=2))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            if not args.watch:
                raise
            print(f"DR progress publication will retry: {type(error).__name__}", file=sys.stderr, flush=True)
        if not args.watch:
            return
        time.sleep(10)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
