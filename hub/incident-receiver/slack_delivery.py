"""Deliver only to the dedicated Slack incoming webhook configured by the operator."""

import json
import re
from urllib.request import Request, urlopen


class SlackWebhook:
    def __init__(self, webhook_file, post=urlopen):
        url = webhook_file.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+", url):
            raise ValueError("expected a dedicated Slack incoming webhook")
        self.url = url
        self.post = post
        self.attempted = {}

    def send(self, key, preview, *, revision="", store=None):
        body = json.dumps(preview, ensure_ascii=False).encode()
        request = Request(self.url, data=body, headers={"Content-Type": "application/json"})
        receipt = (key, revision)
        if store is None:
            prior = self.attempted.get(receipt)
            if prior is None:
                self.attempted[receipt] = "unconfirmed"
        else:
            attempt, prior = store.reserve_slack_delivery(key, revision)
        if prior is not None:
            return "already_delivered" if prior == "delivered" else "unconfirmed"
        try:
            with self.post(request, timeout=4) as response:
                if response.status != 200 or response.read(32).strip() != b"ok":
                    return "unconfirmed"
        except OSError:
            return "unconfirmed"
        if store is None:
            self.attempted[receipt] = "delivered"
        else:
            store.confirm_slack_delivery(key, attempt)
        return "delivered"
