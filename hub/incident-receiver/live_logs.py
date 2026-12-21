"""Bounded VictoriaLogs query for the JAMMY dispatcher diagnostic trial."""

import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


TRIAL_ALERT = "JammyTrialDispatcherLogRead"
QUEUE_TRIAL = "JammyTrialIntakeBacklog"
ROWS_LIMIT = 24
BYTES_LIMIT = 96 * 1024
SCOPES = {(TRIAL_ALERT, "a"): "dispatcher", (QUEUE_TRIAL, "a"): "archiver"}


def observe(base, incident):
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/?", base):
        raise ValueError("VictoriaLogs must use the approved loopback tunnel")
    target = urlsplit(base)
    service = SCOPES.get((incident["alertname"], incident["site"]))
    if service is None:
        raise ValueError("unsupported live log query")
    until = datetime.fromisoformat(incident["starts_at"])
    query = f'site:="jammy-a" AND namespace:="jammy" AND service:="{service}" | fields _time, level'
    params = {"query": query, "start": (until - timedelta(minutes=5)).isoformat(),
              "end": until.isoformat(), "limit": str(ROWS_LIMIT)}
    request = Request(f"http://{target.netloc}/select/logsql/query", data=urlencode(params).encode())
    with urlopen(request, timeout=3) as response:
        raw = response.read(BYTES_LIMIT + 1)
    if len(raw) > BYTES_LIMIT:
        raise ValueError("VictoriaLogs response exceeded the trial limit")
    lines = [json.loads(line) for line in raw.splitlines()]
    if len(lines) > ROWS_LIMIT or any(not isinstance(row, dict) for row in lines):
        raise ValueError("unexpected VictoriaLogs response")
    errors = sum(str(row.get("level", "")).upper() in ("ERROR", "FATAL", "PANIC") for row in lines)
    return {"site": "jammy-a", "service": service, "window_minutes": 5,
            "returned_rows": len(lines), "error_rows_in_sample": errors, "limit_reached": len(lines) == ROWS_LIMIT}
