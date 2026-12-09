"""Audit log: every question, answer, and blocked request, with timestamps.

Stored in the same SQLite database as the transcripts.
"""

from datetime import datetime, timezone

import transcript_store

AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id INTEGER,
    at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    asker TEXT,
    question TEXT,
    answer TEXT,
    filter_reasons TEXT
);
CREATE TABLE IF NOT EXISTS participants (
    meeting_id INTEGER NOT NULL REFERENCES meetings(id),
    name TEXT NOT NULL,
    PRIMARY KEY (meeting_id, name)
);
CREATE TABLE IF NOT EXISTS approvals (
    meeting_id INTEGER NOT NULL REFERENCES meetings(id),
    name TEXT NOT NULL,
    PRIMARY KEY (meeting_id, name)
);
"""


def connect():
    conn = transcript_store.connect()
    conn.executescript(AUDIT_SCHEMA)
    return conn


def log_event(conn, event_type, meeting_id=None, asker=None, question=None, answer=None, filter_reasons=None):
    conn.execute(
        "INSERT INTO audit_events (meeting_id, at, event_type, asker, question, answer, filter_reasons) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            meeting_id,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            event_type,
            asker,
            question,
            answer,
            ",".join(filter_reasons) if filter_reasons else None,
        ),
    )
    conn.commit()


def delete_meeting_records(conn, meeting_id):
    """Removes a meeting's transcript and audit entries, for a host's deletion request."""
    conn.execute("DELETE FROM segments WHERE meeting_id = ?", (meeting_id,))
    conn.execute("DELETE FROM audit_events WHERE meeting_id = ?", (meeting_id,))
    conn.execute("DELETE FROM participants WHERE meeting_id = ?", (meeting_id,))
    conn.execute("DELETE FROM approvals WHERE meeting_id = ?", (meeting_id,))
    conn.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
    conn.commit()
