"""Allow-list the observations a business portal may read."""

import json
from datetime import datetime, timedelta, timezone


SERVICE_STATES = {"available", "degraded", "unavailable", "checking"}
DATA_STATES = {"fresh", "stale", "partial", "checking"}
SNAPSHOT_MAX_AGE = timedelta(minutes=2)  # Two missed one-minute probe updates.


def stamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.utcoffset() is None:
        raise ValueError("expected a timestamp with a time zone")
    return result.astimezone(timezone.utc)


def read_public_status(path, now=None):
    checking = {"service": {"state": "checking"}, "data": {"state": "checking", "as_of": None},
                "last_checked_at": None}
    if path is None:
        return checking
    try:
        with path.open("rb") as stream:
            payload = stream.read(8193)
        if len(payload) > 8192:
            return checking
        snapshot = json.loads(payload)
        checked = stamp(snapshot["last_checked_at"])
        age = (now or datetime.now(timezone.utc)) - checked
        if not timedelta(0) <= age <= SNAPSHOT_MAX_AGE:
            return checking
        service, data = snapshot["service"]["state"], snapshot["data"]["state"]
        raw_as_of = snapshot["data"].get("as_of")
        as_of = stamp(raw_as_of) if raw_as_of is not None else None
        if (service not in SERVICE_STATES or data not in DATA_STATES
                or (data != "checking" and as_of is None) or (as_of is not None and as_of > checked)):
            return checking
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return checking
    result = {"service": {"state": service},
              "data": {"state": data, "as_of": as_of.isoformat() if as_of is not None else None},
              "last_checked_at": checked.isoformat()}
    window = snapshot["data"].get("affected_window")
    if data == "partial" and isinstance(window, dict):
        try:
            start, end = stamp(window["start"]), stamp(window["end"])
            if start < end <= checked:
                result["data"]["affected_window"] = {"start": start.isoformat(), "end": end.isoformat()}
        except (KeyError, TypeError, AttributeError, ValueError):
            pass
    return result
