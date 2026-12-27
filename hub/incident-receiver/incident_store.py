"""Persist locally verified incident reports and their changes."""

import json
import os
import sqlite3
import time
from contextlib import closing


class IncidentStore:
    def __init__(self, path):
        self.path = path
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS incident_reports (
                sequence INTEGER PRIMARY KEY,
                incident_id TEXT NOT NULL,
                first_checked_at TEXT NOT NULL,
                last_checked_at TEXT NOT NULL,
                snapshot TEXT NOT NULL
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS incident_reports_by_id
                        ON incident_reports (incident_id, sequence DESC)""")
            db.execute("""CREATE TABLE IF NOT EXISTS incident_slack_delivery (
                incident_id TEXT PRIMARY KEY,
                revision TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                outcome TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS incident_slack_revision (
                incident_id TEXT NOT NULL,
                revision TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                outcome TEXT NOT NULL,
                PRIMARY KEY (incident_id, revision),
                UNIQUE (incident_id, attempt)
            )""")
            db.execute("""INSERT OR IGNORE INTO incident_slack_revision
                          SELECT incident_id, revision, attempt, outcome FROM incident_slack_delivery""")
            db.execute("""CREATE TABLE IF NOT EXISTS incident_investigations (
                            incident_id TEXT PRIMARY KEY,
                            probe TEXT NOT NULL,
                            leased_until REAL NOT NULL DEFAULT 0,
                            result TEXT
                        )""")

    def connect(self):
        return sqlite3.connect(self.path, timeout=2)

    def record(self, reports, investigations=None):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for incident_id, report in reports.items():
                snapshot = {key: value for key, value in report.items() if key != "last_checked_at"}
                encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
                checked_at = report["last_checked_at"]
                latest = db.execute("""SELECT sequence, snapshot FROM incident_reports
                                    WHERE incident_id = ? ORDER BY sequence DESC LIMIT 1""",
                                    (incident_id,)).fetchone()
                if latest is not None and latest[1] == encoded:
                    db.execute("UPDATE incident_reports SET last_checked_at = ? WHERE sequence = ?",
                               (checked_at, latest[0]))
                    continue
                db.execute("""INSERT INTO incident_reports
                            (incident_id, first_checked_at, last_checked_at, snapshot)
                            VALUES (?, ?, ?, ?)""", (incident_id, checked_at, checked_at, encoded))
            for incident_id, probe in (investigations or {}).items():
                db.execute("INSERT OR IGNORE INTO incident_investigations (incident_id, probe) VALUES (?, ?)",
                           (incident_id, json.dumps(probe)))

    def claim_investigation(self):
        now = time.time()
        with closing(self.connect()) as db, db:
            row = db.execute("""UPDATE incident_investigations SET leased_until = ?
                                WHERE incident_id = (
                                    SELECT incident_id FROM incident_investigations
                                    WHERE result IS NULL AND leased_until <= ? ORDER BY rowid LIMIT 1
                                ) RETURNING incident_id, probe""", (now + 60, now)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def finish_investigation(self, incident_id, result):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE incident_investigations SET result = ? WHERE incident_id = ? AND result IS NULL",
                       (json.dumps(result, ensure_ascii=False), incident_id))

    def investigation(self, incident_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT result FROM incident_investigations WHERE incident_id = ?",
                             (incident_id,)).fetchone()
        if row is None:
            return None
        return json.loads(row[0]) if row[0] else {"state": "queued"}

    def latest(self, incident_id):
        with closing(self.connect()) as db:
            row = db.execute("""SELECT last_checked_at, snapshot FROM incident_reports
                             WHERE incident_id = ? ORDER BY sequence DESC LIMIT 1""",
                             (incident_id,)).fetchone()
        if row is None:
            return None
        return {**json.loads(row[1]), "last_checked_at": row[0]}

    def history(self, incident_id):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT first_checked_at, last_checked_at, snapshot FROM incident_reports
                              WHERE incident_id = ? ORDER BY sequence DESC LIMIT 100""",
                              (incident_id,)).fetchall()
        return [{**json.loads(snapshot), "first_checked_at": first, "last_checked_at": last}
                for first, last, snapshot in rows]

    def recent(self):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT snapshot FROM incident_reports WHERE sequence IN (
                                    SELECT max(sequence) FROM incident_reports GROUP BY incident_id
                                ) ORDER BY last_checked_at DESC, sequence DESC LIMIT 6""").fetchall()
        return [json.loads(snapshot) for (snapshot,) in rows]

    def reserve_slack_delivery(self, incident_id, revision):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            known = db.execute("""SELECT outcome FROM incident_slack_revision
                                  WHERE incident_id = ? AND revision = ?""",
                               (incident_id, revision)).fetchone()
            if known is not None:
                return None, known[0]
            latest = db.execute("""SELECT revision, attempt, outcome
                                  FROM incident_slack_delivery WHERE incident_id = ?""",
                                (incident_id,)).fetchone()
            if latest and latest[0] == revision:
                return None, latest[2]
            attempt = latest[1] + 1 if latest else 1
            db.execute("""INSERT INTO incident_slack_revision (incident_id, revision, attempt, outcome)
                          VALUES (?, ?, ?, 'unconfirmed')""", (incident_id, revision, attempt))
            # Keep the latest receipt available to older receivers during rollback.
            db.execute("""INSERT INTO incident_slack_delivery (incident_id, revision, attempt, outcome)
                          VALUES (?, ?, ?, 'unconfirmed')
                          ON CONFLICT(incident_id) DO UPDATE
                          SET revision = excluded.revision, attempt = excluded.attempt,
                              outcome = excluded.outcome""", (incident_id, revision, attempt))
        return attempt, None

    def confirm_slack_delivery(self, incident_id, attempt):
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE incident_slack_revision SET outcome = 'delivered'
                          WHERE incident_id = ? AND attempt = ?""", (incident_id, attempt))
            db.execute("""UPDATE incident_slack_delivery SET outcome = 'delivered'
                          WHERE incident_id = ? AND attempt = ?""", (incident_id, attempt))
