"""Route approved trial alerts to read-only evidence collectors."""

from concurrent.futures import ThreadPoolExecutor

import live_logs
import live_queue_metrics


def collect(fetch, endpoint, incident):
    if endpoint is None:
        return {"state": "not_configured"}
    try:
        return {"state": "read", **fetch(endpoint, incident)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return {"state": "unavailable"}


def investigate(incident, logs_endpoint, metrics_endpoint):
    route = incident["alertname"], incident["site"]
    if route not in live_logs.SCOPES:
        return {}
    if route[0] == live_logs.TRIAL_ALERT:
        return {"logs": collect(live_logs.observe, logs_endpoint, incident)}
    with ThreadPoolExecutor(max_workers=2) as workers:
        logs = workers.submit(collect, live_logs.observe, logs_endpoint, incident)
        queues = workers.submit(collect, live_queue_metrics.observe, metrics_endpoint, incident)
        return {"logs": logs.result(), "queues": queues.result()}
