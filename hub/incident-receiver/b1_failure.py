"""Validate B1 failure receipts from the dedicated loopback publisher."""

from datetime import datetime, timezone
import hashlib
import hmac
import json
import re

from settlement_investigation import SETTLEMENT_ID


ALERT_NAME = "JammyB1SettlementFinalFailure"
MEDIA_TYPE = "application/vnd.jammy.b1-settlement-failure+json"
FIELDS = {"run_id", "task_id", "try_number", "error_code", "settlement_id", "occurred_at"}


def authenticated(token_file, header):
    if token_file is None:
        return False
    with token_file.open("rb") as source:
        token = source.read(257).strip()
    if not re.fullmatch(rb"[A-Za-z0-9_-]{32,128}", token):
        raise OSError("Invalid B1 incident publisher credential")
    return hmac.compare_digest(b"Bearer " + token, header.encode("utf-8"))


def failure_event(event):
    if not isinstance(event, dict) or set(event) != FIELDS:
        raise ValueError("Invalid B1 failure receipt")
    run = event["run_id"]
    task = event["task_id"]
    attempt = event["try_number"]
    code = event["error_code"]
    settlement_id = event["settlement_id"]
    if (not isinstance(run, str) or not re.fullmatch(r"[A-Za-z0-9_.:+@~-]{1,250}", run)
            or task not in ("reconcile_window", "write_result") or type(attempt) is not int
            or not 0 < attempt <= 2_147_483_647 or not isinstance(code, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code)):
        raise ValueError("Invalid B1 failure identity")
    if settlement_id is not None and (task != "write_result" or not isinstance(settlement_id, str)
                                      or not SETTLEMENT_ID.fullmatch(settlement_id)):
        raise ValueError("Invalid B1 settlement reference")
    started = datetime.fromisoformat(event["occurred_at"])
    if started.tzinfo is None:
        raise ValueError("A B1 failure requires a timezone")
    fingerprint = hashlib.sha256(json.dumps(["b1-settlement", run, task, attempt]).encode()).hexdigest()[:16]
    return {"labels": {"alertname": ALERT_NAME, "site": "b1"}, "fingerprint": fingerprint,
            "startsAt": started.astimezone(timezone.utc).isoformat()}, settlement_id
