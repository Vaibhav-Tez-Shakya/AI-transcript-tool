"""Copies meeting transcripts from the local database to a Google Sheet.

Layout: one tab per day (named by the meeting's local date). Each meeting is one row in that day's tab, with the
whole transcript in one cell. A meeting's row is updated as the meeting goes on, so it always holds the full transcript.
The local database stays the main record. If Google can't be reached, nothing is lost: the next sync sends it.

Setup: see config\\.env (GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_SHEET_ID).
Tokens are stored encrypted with Windows (DPAPI), like the Zoom tokens.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import transcript_store
from transcribe import ROOT
from zoom_oauth import protect, unprotect, read_env

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
REDIRECT_URI = "http://127.0.0.1:8766/callback"
TOKEN_FILE = ROOT / "data" / "google_tokens.bin"
HEADERS = ["Meeting ID", "Title", "Start (local)", "End (local)", "Participants", "Transcript", "MOM / Action Items"]
LAST_COLUMN = "G"

SYNC_SCHEMA = """
CREATE TABLE IF NOT EXISTS sheet_meeting_rows (
    meeting_id INTEGER PRIMARY KEY REFERENCES meetings(id),
    day TEXT NOT NULL,
    row_number INTEGER NOT NULL,
    transcript_hash TEXT NOT NULL
);
"""


# ---- Sign-in (same PKCE flow as Zoom, with Google's endpoints) ----

class _Callback(BaseHTTPRequestHandler):
    def do_GET(self):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        self.server.received = {k: v[0] for k, v in params.items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"<p>Cruz Scribe is connected to Google Sheets. You can close this window.</p>")

    def log_message(self, format, *args):
        pass


def _token_request(fields, client_id, client_secret):
    if client_secret:
        fields = {**fields, "client_secret": client_secret}
    body = urllib.parse.urlencode({"client_id": client_id, **fields}).encode("ascii")
    request = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def sign_in(client_id, client_secret):
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    query = urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT_URI,
        "scope": SCOPE, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent",
    })
    server = HTTPServer(("127.0.0.1", 8766), _Callback)
    server.timeout = 300
    server.received = None
    print("Opening the Google sign-in page in your browser...")
    webbrowser.open(f"{AUTH_URL}?{query}")
    server.handle_request()
    server.server_close()

    received = server.received or {}
    if received.get("error"):
        raise RuntimeError(f"Google sign-in was refused: {received['error']}")
    if received.get("state") != state:
        raise RuntimeError("Sign-in state did not match. Try again.")

    tokens = _token_request({"grant_type": "authorization_code", "code": received["code"],
                             "redirect_uri": REDIRECT_URI, "code_verifier": verifier}, client_id, client_secret)
    save_tokens(tokens)
    return tokens


_ENV_TOKEN_CACHE = {}


def save_tokens(tokens):
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    record = dict(tokens)
    record["expires_at"] = int(time.time()) + int(tokens.get("expires_in", 3600))
    try:
        TOKEN_FILE.write_bytes(protect(json.dumps(record).encode("utf-8")))
    except Exception:
        pass  # Non-Windows / DPAPI unavailable: keep in-memory cache via _ENV_TOKEN_CACHE


class GoogleAuthExpiredError(Exception):
    pass


def access_token(client_id, client_secret):
    """Returns a valid access token, refreshing it when it's close to expiring.
    Supports local DPAPI token file and portable GOOGLE_REFRESH_TOKEN env fallback."""
    saved = None
    if TOKEN_FILE.exists():
        try:
            saved = json.loads(unprotect(TOKEN_FILE.read_bytes()).decode("utf-8"))
        except Exception:
            saved = None

    if saved is None:
        env_refresh = os.getenv("GOOGLE_REFRESH_TOKEN", "").strip()
        if not env_refresh:
            try:
                env_refresh = (read_env() or {}).get("GOOGLE_REFRESH_TOKEN", "").strip()
            except Exception:
                env_refresh = ""
        if env_refresh:
            if _ENV_TOKEN_CACHE.get("refresh_token") == env_refresh and _ENV_TOKEN_CACHE.get("expires_at", 0) - time.time() >= 60:
                return _ENV_TOKEN_CACHE["access_token"]
            saved = {"refresh_token": env_refresh, "expires_at": 0}
        elif not TOKEN_FILE.exists():
            raise GoogleAuthExpiredError("No Google token found. Run with --auth to sign in or set GOOGLE_REFRESH_TOKEN.")
        else:
            raise GoogleAuthExpiredError("Corrupt or non-portable token file. Run with --auth or set GOOGLE_REFRESH_TOKEN.")

    if saved.get("expires_at", 0) - time.time() < 60:
        try:
            fresh = _token_request({"grant_type": "refresh_token", "refresh_token": saved["refresh_token"]},
                                   client_id, client_secret)
            fresh.setdefault("refresh_token", saved["refresh_token"])
            fresh["expires_at"] = int(time.time()) + int(fresh.get("expires_in", 3600))
            _ENV_TOKEN_CACHE.update(fresh)
            save_tokens(fresh)
            saved = fresh
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="ignore")
            if "invalid_grant" in err_body:
                raise GoogleAuthExpiredError("Google OAuth token expired or revoked (invalid_grant). Re-authentication required.")
            raise
    return saved["access_token"]


# ---- Sheets calls ----

def _api(token, method, url, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def local_day(started_at):
    """The meeting's date in this PC's time zone, as YYYY-MM-DD. Each day gets its own tab."""
    return datetime.fromisoformat(started_at).astimezone().strftime("%Y-%m-%d")


def local_time(started_at):
    return datetime.fromisoformat(started_at).astimezone().strftime("%H:%M")


_FORMATTED_TABS = set()


def format_day_tab(token, sheet_id, tab_id):
    """Compact 21px clipped layout matching 2026-11-10: frozen bold header, CLIP/MIDDLE, 130px A-G."""
    widths = [130, 130, 130, 130, 130, 130, 130]
    requests = [
        {"updateSheetProperties": {"properties": {"sheetId": tab_id, "gridProperties": {"frozenRowCount": 1}},
                                   "fields": "gridProperties.frozenRowCount"}},
        {"repeatCell": {"range": {"sheetId": tab_id, "startColumnIndex": 0, "endColumnIndex": 7},
                        "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP", "verticalAlignment": "MIDDLE",
                                                       "textFormat": {"bold": False}}},
                        "fields": "userEnteredFormat(wrapStrategy,verticalAlignment,textFormat.bold)"}},
        {"repeatCell": {"range": {"sheetId": tab_id, "startRowIndex": 0, "endRowIndex": 1,
                                  "startColumnIndex": 0, "endColumnIndex": 7},
                        "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP", "verticalAlignment": "MIDDLE",
                                                       "textFormat": {"bold": True}}},
                        "fields": "userEnteredFormat(wrapStrategy,verticalAlignment,textFormat.bold)"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": tab_id, "dimension": "ROWS", "startIndex": 0, "endIndex": 1000},
            "properties": {"pixelSize": 21}, "fields": "pixelSize"}},
    ]
    for index, width in enumerate(widths):
        requests.append({"updateDimensionProperties": {
            "range": {"sheetId": tab_id, "dimension": "COLUMNS", "startIndex": index, "endIndex": index + 1},
            "properties": {"pixelSize": width}, "fields": "pixelSize"}})
    _api(token, "POST", f"{SHEETS_URL}/{sheet_id}:batchUpdate", {"requests": requests})


def _format_meeting_row(token, sheet_id, tab_id, row_number):
    requests = [
        {"repeatCell": {"range": {"sheetId": tab_id, "startRowIndex": row_number - 1, "endRowIndex": row_number,
                                  "startColumnIndex": 0, "endColumnIndex": 7},
                        "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP", "verticalAlignment": "MIDDLE",
                                                       "textFormat": {"bold": False}}},
                        "fields": "userEnteredFormat(wrapStrategy,verticalAlignment,textFormat.bold)"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": tab_id, "dimension": "ROWS", "startIndex": row_number - 1, "endIndex": row_number},
            "properties": {"pixelSize": 21}, "fields": "pixelSize"}},
    ]
    _api(token, "POST", f"{SHEETS_URL}/{sheet_id}:batchUpdate", {"requests": requests})


def ensure_day_tab(token, sheet_id, day):
    """Creates or ensures compact formatting on the tab for this day, returning tab_id."""
    meta = _api(token, "GET", f"{SHEETS_URL}/{sheet_id}?fields=sheets.properties.title,sheets.properties.sheetId")
    title_to_id = {sheet["properties"]["title"]: sheet["properties"]["sheetId"] for sheet in meta.get("sheets", [])}
    tab_id = title_to_id.get(day)
    if tab_id is None:
        created = _api(token, "POST", f"{SHEETS_URL}/{sheet_id}:batchUpdate",
                       {"requests": [{"addSheet": {"properties": {"title": day}}}]})
        tab_id = created["replies"][0]["addSheet"]["properties"]["sheetId"]
        quoted = urllib.parse.quote(f"'{day}'!A1")
        _api(token, "POST", f"{SHEETS_URL}/{sheet_id}/values/{quoted}:append?valueInputOption=RAW",
             {"values": [HEADERS]})
        format_day_tab(token, sheet_id, tab_id)
        _FORMATTED_TABS.add(day)
    elif day not in _FORMATTED_TABS:
        format_day_tab(token, sheet_id, tab_id)
        _FORMATTED_TABS.add(day)
    return tab_id


def _append_meeting_row(token, sheet_id, day, values, tab_id=None):
    """Adds a meeting's row at the bottom of the day's tab. Returns the row number it was written to."""
    quoted = urllib.parse.quote(f"'{day}'!A1")
    result = _api(token, "POST", f"{SHEETS_URL}/{sheet_id}/values/{quoted}:append"
                                 f"?valueInputOption=RAW&insertDataOption=INSERT_ROWS", {"values": [values]})
    updated = result["updates"]["updatedRange"]  # for example "'2026-11-05'!A3:F3"
    row_num = int(re.search(r"!A(\d+):", updated).group(1))
    if tab_id is not None:
        _format_meeting_row(token, sheet_id, tab_id, row_num)
    return row_num


def _update_meeting_row(token, sheet_id, day, row_number, values):
    quoted = urllib.parse.quote(f"'{day}'!A{row_number}:{LAST_COLUMN}{row_number}")
    _api(token, "PUT", f"{SHEETS_URL}/{sheet_id}/values/{quoted}?valueInputOption=RAW", {"values": [values]})


# ---- Sync ----

def _meeting_values(conn, meeting):
    """One row for the meeting: details, participants, and the whole transcript in one cell."""
    segments = conn.execute(
        "SELECT start_sec, speaker, text FROM segments WHERE meeting_id = ? ORDER BY start_sec",
        (meeting["id"],),
    ).fetchall()
    transcript = "\n".join(
        f"[{int(s['start_sec']) // 60:02d}:{int(s['start_sec']) % 60:02d}] {s['speaker'] or 'Speaker'}: {s['text'].strip()}"
        for s in segments
    )
    db_people = [r["name"] for r in conn.execute(
        "SELECT name FROM participants WHERE meeting_id = ? ORDER BY name", (meeting["id"],))]
    db_speakers = [r["speaker"] for r in conn.execute(
        "SELECT DISTINCT speaker FROM segments WHERE meeting_id = ? AND speaker IS NOT NULL AND speaker != '' AND speaker NOT IN ('Speaker', 'Participant', 'Attendee', 'Unknown')", (meeting["id"],))]
    # Merge and deduplicate all attendees and actual speakers
    people = sorted(list(set(db_people + db_speakers)))
    if not people:
        people = [r["speaker"] for r in conn.execute(
            "SELECT DISTINCT speaker FROM segments WHERE meeting_id = ? AND speaker IS NOT NULL AND speaker != ''", (meeting["id"],))]
    end = segments[-1]["start_sec"] if segments else 0
    return [
        str(meeting["id"]),
        meeting["title"],
        local_time(meeting["started_at"]),
        f"{int(end) // 60:02d}:{int(end) % 60:02d} into the meeting",
        ", ".join(people),
        transcript,
        (meeting["mom"] if "mom" in meeting.keys() and meeting["mom"] else ""),
    ]


def sync(conn):
    """Writes each meeting's row to the sheet, creating it or updating it when the transcript has changed.
    Returns the number of meetings written."""
    conn.executescript(SYNC_SCHEMA)
    env = read_env()
    client_id, client_secret = env["GOOGLE_CLIENT_ID"], env.get("GOOGLE_CLIENT_SECRET", "")
    sheet_id = env["GOOGLE_SHEET_ID"]
    token = access_token(client_id, client_secret)

    meetings = conn.execute(
        "SELECT m.id, m.title, m.started_at, m.mom FROM meetings m "
        "WHERE EXISTS (SELECT 1 FROM segments s WHERE s.meeting_id = m.id) ORDER BY m.id"
    ).fetchall()

    written = 0
    for meeting in meetings:
        values = _meeting_values(conn, meeting)
        digest = hashlib.sha256("\x1f".join(values).encode("utf-8")).hexdigest()
        existing = conn.execute(
            "SELECT day, row_number, transcript_hash FROM sheet_meeting_rows WHERE meeting_id = ?", (meeting["id"],)
        ).fetchone()
        if existing and existing["transcript_hash"] == digest:
            continue  # nothing new for this meeting

        day = local_day(meeting["started_at"])
        tab_id = ensure_day_tab(token, sheet_id, day)
        if existing and existing["day"] == day:
            _update_meeting_row(token, sheet_id, day, existing["row_number"], values)
            row_number = existing["row_number"]
        else:
            row_number = _append_meeting_row(token, sheet_id, day, values, tab_id=tab_id)
        conn.execute(
            "INSERT OR REPLACE INTO sheet_meeting_rows (meeting_id, day, row_number, transcript_hash) VALUES (?, ?, ?, ?)",
            (meeting["id"], day, row_number, digest),
        )
        conn.commit()
        written += 1
    return written


def main():
    import sys
    env = read_env()
    client_id, client_secret = env.get("GOOGLE_CLIENT_ID", ""), env.get("GOOGLE_CLIENT_SECRET", "")
    if not client_id:
        raise SystemExit("Add GOOGLE_CLIENT_ID to config\\.env first")

    force_auth = any(arg in sys.argv for arg in ("--auth", "--reauth", "-a"))
    if force_auth or not TOKEN_FILE.exists():
        sign_in(client_id, client_secret)
        print("Signed in to Google. Tokens saved encrypted.")
    else:
        try:
            access_token(client_id, client_secret)
        except GoogleAuthExpiredError:
            print("Google OAuth token is expired or revoked. Opening browser to re-authenticate...")
            sign_in(client_id, client_secret)
            print("Successfully re-authenticated with Google!")

    conn = transcript_store.connect()
    written = sync(conn)
    print(f"Wrote {written} meeting row(s) to the sheet, one row per meeting.")
    conn.close()


if __name__ == "__main__":
    main()
