"""SQLite store for meetings and their transcript segments."""

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "cruzscribe.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    meeting_number TEXT,
    started_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id INTEGER NOT NULL REFERENCES meetings(id),
    start_sec REAL NOT NULL,
    end_sec REAL NOT NULL,
    speaker TEXT,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_segments_meeting ON segments(meeting_id, start_sec);

CREATE TABLE IF NOT EXISTS participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id INTEGER NOT NULL REFERENCES meetings(id),
    name TEXT NOT NULL,
    UNIQUE(meeting_id, name)
);
"""


# Full-text search over transcript lines. It is created once and kept up to date automatically by the
# triggers, so every new meeting is searchable with no setup.
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(text, content='segments', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS segments_ai AFTER INSERT ON segments BEGIN
    INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS segments_ad AFTER DELETE ON segments BEGIN
    INSERT INTO segments_fts(segments_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS segments_au AFTER UPDATE ON segments BEGIN
    INSERT INTO segments_fts(segments_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
END;
"""


def connect(db_path=DB_PATH):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    existed = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'segments_fts'").fetchone()
    conn.executescript(FTS_SCHEMA)
    if not existed:
        conn.execute("INSERT INTO segments_fts(segments_fts) VALUES ('rebuild')")  # index lines stored before
        conn.commit()
    return conn


def search_context(terms, max_matches=20, window=2, meeting_id=None):
    """Full-text search over stored transcript lines (scoped to `meeting_id` when provided, else all meetings).
    Returns "speaker: text" lines for each match, plus `window` lines before and after it for context."""
    words = []
    for t in terms or []:
        w = re.sub(r"[^\w]", "", t or "")
        if len(w) >= 3 and w.lower() not in [x.lower() for x in words]:
            words.append(w)
    if not words:
        return []
    match = " OR ".join(f'"{w}"' for w in words)
    conn = connect()
    try:
        if meeting_id is not None:
            hits = [r[0] for r in conn.execute(
                "SELECT f.rowid FROM segments_fts f JOIN segments s ON s.id = f.rowid "
                "WHERE segments_fts MATCH ? AND s.meeting_id = ? ORDER BY f.rank LIMIT ?",
                (match, meeting_id, max_matches)).fetchall()]
        else:
            hits = [r[0] for r in conn.execute(
                "SELECT rowid FROM segments_fts WHERE segments_fts MATCH ? ORDER BY rank LIMIT ?",
                (match, max_matches)).fetchall()]
        if not hits:
            return []
        ids = set()
        for h in hits:
            ids.update(range(h - window, h + window + 1))
        placeholders = ",".join("?" * len(ids))
        if meeting_id is not None:
            rows = conn.execute(
                f"SELECT id, speaker, text FROM segments WHERE id IN ({placeholders}) AND meeting_id = ? ORDER BY id",
                (*ids, meeting_id)).fetchall()
        else:
            rows = conn.execute(
                f"SELECT id, speaker, text FROM segments WHERE id IN ({placeholders}) ORDER BY id",
                tuple(ids)).fetchall()
        return [f"{r['speaker'] or 'Attendee'}: {r['text']}" for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def create_meeting(conn, title, meeting_number=None):
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO meetings (title, meeting_number, started_at) VALUES (?, ?, ?)",
        (title, meeting_number, started),
    )
    conn.commit()
    return cur.lastrowid


def add_segments(conn, meeting_id, segments, speaker=None):
    """Stores transcript lines. Each line may carry its own speaker; otherwise the given speaker is used."""
    conn.executemany(
        "INSERT INTO segments (meeting_id, start_sec, end_sec, speaker, text) VALUES (?, ?, ?, ?, ?)",
        [(meeting_id, s["start"], s["end"], s.get("speaker", speaker), s["text"].strip())
         for s in segments if s["text"].strip()],
    )
    conn.commit()


def get_transcript(conn, meeting_id):
    rows = conn.execute(
        "SELECT start_sec, end_sec, speaker, text FROM segments WHERE meeting_id = ? ORDER BY start_sec",
        (meeting_id,),
    ).fetchall()
    return [dict(r) for r in rows]
