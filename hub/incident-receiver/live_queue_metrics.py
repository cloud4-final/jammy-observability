"""Read raw-a1/raw-a2 queue evidence without changing stream or consumer state."""

import json
import math
import re
from datetime import datetime
from urllib.parse import urlencode
from urllib.request import urlopen


FILTER = 'site="jammy-a",consumer_name=~"processor|archiver",stream_name=~"raw-a1|raw-a2"'
QUERY = " or ".join(
    f'label_replace(max by (consumer_name,stream_name) (max_over_time(jetstream_consumer_num_{metric}{{{FILTER}}}[5m])), '
    f'"queue_state", "{metric}", "__name__", ".*")' for metric in ("pending", "ack_pending")
)
EXPECTED = {(consumer, stream, status) for consumer in ("processor", "archiver")
            for stream in ("raw-a1", "raw-a2") for status in ("pending", "ack_pending")}


def observe(base, incident):
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/?", base):
        raise ValueError("VictoriaMetrics requires the approved local tunnel")
    stamp = datetime.fromisoformat(incident["starts_at"]).timestamp()
    params = urlencode({"query": QUERY, "time": stamp, "timeout": "3s"})
    with urlopen(base.rstrip("/") + "/api/v1/query?" + params, timeout=4) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("queue telemetry exceeds the trial limit")
    payload = json.loads(raw)
    if payload["status"] != "success" or payload["data"]["resultType"] != "vector":
        raise ValueError("expected VictoriaMetrics instant vector")
    observed = {}
    for point in payload["data"]["result"]:
        labels = point["metric"]
        key = tuple(labels.get(name) for name in ("consumer_name", "stream_name", "queue_state"))
        value = float(point["value"][1])
        if key not in EXPECTED or key in observed or not math.isfinite(value) or value < 0:
            raise ValueError("unexpected or conflicting queue metric")
        observed[key] = value
    return {"window_minutes": 5, "complete": observed.keys() == EXPECTED,
            "series_received": len(observed), "series_expected": len(EXPECTED),
            "max_by_consumer": {consumer: {status: max((value for (c, _, s), value in observed.items()
                                                       if c == consumer and s == status), default=None)
                                             for status in ("pending", "ack_pending")}
                                for consumer in ("processor", "archiver")}}
