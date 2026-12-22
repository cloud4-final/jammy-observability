"""An earlier incident judgment should not notify Slack twice."""

from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hub" / "incident-receiver"))
from incident_store import IncidentStore
from slack_delivery import SlackWebhook


class Response:
    status = 200

    def read(self, _limit):
        return b"ok"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class SlackRevisionTest(unittest.TestCase):
    def test_same_judgment_after_a_change_and_restart_is_not_sent(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # Invalid for a real Slack workspace. All calls use the injected transport.
            path = root / "test-hook"
            path.write_text("https://hooks.slack.com/services/ExampleTeam/ExampleHook/ExampleToken")
            posts = []

            def post(request, *, timeout):
                posts.append(request.data)
                return Response()

            database = root / "incidents.sqlite"
            initial = SlackWebhook(path, post)
            store = IncidentStore(database)
            for revision in ("waiting", "trace_verified"):
                self.assertEqual(initial.send("incident-1", {}, revision=revision, store=store), "delivered")
            restarted = SlackWebhook(path, post)
            self.assertEqual(restarted.send("incident-1", {}, revision="waiting", store=IncidentStore(database)),
                             "already_delivered")
            self.assertEqual(len(posts), 2)
            self.assertEqual(restarted.send("incident-2", {}, revision="waiting", store=IncidentStore(database)),
                             "delivered")
            self.assertEqual(len(posts), 3)

    def test_legacy_unconfirmed_receipt_is_not_retried_after_new_judgment(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "incidents.sqlite"
            with sqlite3.connect(path) as db:
                db.execute("""CREATE TABLE incident_slack_delivery (
                    incident_id TEXT PRIMARY KEY, revision TEXT NOT NULL, attempt INTEGER NOT NULL,
                    outcome TEXT NOT NULL)""")
                db.execute("INSERT INTO incident_slack_delivery VALUES ('incident-1', 'pending', 1, 'unconfirmed')")
            store = IncidentStore(path)
            self.assertEqual(store.reserve_slack_delivery("incident-1", "verified"), (2, None))
            store.confirm_slack_delivery("incident-1", 2)
            self.assertEqual(store.reserve_slack_delivery("incident-1", "pending"), (None, "unconfirmed"))
            self.assertEqual(store.reserve_slack_delivery("incident-1", "verified"), (None, "delivered"))


if __name__ == "__main__":
    unittest.main()
