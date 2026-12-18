"""
Cruz Scribe - Cloud Web Dashboard & Bot Runner (FastAPI)
Provides a browser UI and REST API to send Cruz Scribe into Zoom meetings from a cloud server.
"""

import os
import sys
import json
import time
import threading
import subprocess
from collections import deque
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
BOT_SCRIPT = Path(__file__).resolve().parent / "zoom_standalone_bot.py"

app = FastAPI(title="Cruz Scribe Cloud", version="2.0.0")

_state_lock = threading.Lock()
_bot_proc: Optional[subprocess.Popen] = None
_bot_status = "DISCONNECTED"
_current_meeting = ""
_logs = deque(maxlen=400)
_leaving = False


class JoinRequest(BaseModel):
    meeting_id: str
    passcode: str = ""
    bot_name: str = "Cruz Scribe"


def _append_log(line: str):
    global _bot_status
    low = line.lower()
    with _state_lock:
        _logs.append(line)
        if "microphone unmuted" in low or "actively monitoring" in low or "successfully entered" in low:
            _bot_status = "LIVE IN SESSION | RECORDING"
        elif "waiting room" in low or "waiting for host" in low:
            _bot_status = "IN WAITING ROOM"
        elif "connecting to zoom" in low or "launching zoom" in low:
            _bot_status = "CONNECTING"
        elif "disconnected cleanly" in low or "session ended" in low:
            _bot_status = "DISCONNECTED"


def _reader_thread(proc: subprocess.Popen):
    global _bot_proc, _bot_status, _current_meeting, _leaving
    try:
        if proc.stdout:
            for raw in proc.stdout:
                line = raw.strip()
                if line:
                    _append_log(line)
    finally:
        with _state_lock:
            if _bot_proc is proc:
                _bot_proc = None
                _bot_status = "DISCONNECTED"
                _current_meeting = ""
                _leaving = False


@app.get("/health")
def health():
    return {"ok": True, "status": _bot_status}


@app.get("/api/status")
def api_status():
    with _state_lock:
        running = _bot_proc is not None and _bot_proc.poll() is None
        return {
            "running": running,
            "status": _bot_status,
            "meeting_id": _current_meeting,
            "logs": list(_logs),
        }


@app.post("/api/join")
def api_join(req: JoinRequest):
    global _bot_proc, _bot_status, _current_meeting, _leaving
    meeting_id = req.meeting_id.replace(" ", "").replace("-", "").strip()
    if not meeting_id:
        raise HTTPException(status_code=400, detail="Meeting ID is required.")

    with _state_lock:
        if _bot_proc is not None and _bot_proc.poll() is None:
            raise HTTPException(status_code=409, detail="Cruz Scribe is already in a meeting. Disconnect first.")
        _logs.clear()
        _bot_status = "CONNECTING"
        _current_meeting = meeting_id
        _leaving = False

        cmd = [
            sys.executable, "-u", str(BOT_SCRIPT),
            "--meeting", meeting_id,
            "--passcode", req.passcode.strip(),
            "--bot-name", (req.bot_name or "Cruz Scribe").strip(),
        ]
        env = dict(
            os.environ,
            PYTHONIOENCODING="utf-8",
            ZOOM_HEADLESS=os.getenv("ZOOM_HEADLESS", "true"),
            BROWSER_WEBRTC_AUDIO=os.getenv("BROWSER_WEBRTC_AUDIO", "true"),
            ROOM_MIC=os.getenv("ROOM_MIC", "off"),
        )
        _bot_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(ROOT),
        )
        threading.Thread(target=_reader_thread, args=(_bot_proc,), daemon=True).start()
    _append_log(f"Connecting to meeting {meeting_id} as {req.bot_name or 'Cruz Scribe'}...")
    return {"ok": True, "meeting_id": meeting_id}


@app.post("/api/leave")
def api_leave():
    global _leaving, _bot_status
    with _state_lock:
        proc = _bot_proc
        if proc is None or proc.poll() is not None:
            _bot_status = "DISCONNECTED"
            return {"ok": True, "already_stopped": True}
        if _leaving:
            return {"ok": True, "stopping": True}
        _leaving = True
        _bot_status = "DISCONNECTING | SYNCING"
        _logs.append("Disconnecting and flushing final MOM + Google Sheet sync...")

    def _stop_worker():
        try:
            if proc.stdin:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=50.0)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    threading.Thread(target=_stop_worker, daemon=True).start()
    return {"ok": True}


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Cruz Scribe — Cloud Control</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; }
    .card { max-width: 820px; margin: 0 auto; background: #1e293b; border-radius: 12px; padding: 24px; box-shadow: 0 10px 30px rgba(0,0,0,.4); }
    h1 { margin: 0 0 6px; font-size: 22px; color: #38bdf8; }
    .sub { color: #94a3b8; font-size: 13px; margin-bottom: 18px; }
    .row { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }
    input { flex: 1; min-width: 160px; padding: 10px 12px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #fff; font-size: 14px; }
    button { padding: 10px 18px; border: none; border-radius: 8px; font-weight: 600; cursor: pointer; font-size: 14px; }
    .btn-join { background: #0284c7; color: #fff; }
    .btn-leave { background: #dc2626; color: #fff; }
    button:disabled { opacity: 0.45; cursor: not-allowed; }
    .status { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; background: #334155; margin-bottom: 12px; }
    pre { background: #020617; color: #cbd5e1; padding: 14px; border-radius: 8px; height: 380px; overflow-y: auto; font-size: 12.5px; line-height: 1.45; white-space: pre-wrap; word-break: break-word; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Cruz Scribe — Cloud Meeting Bot</h1>
    <div class="sub">Enter a Zoom Meeting ID & Passcode to send Cruz Scribe into the meeting with Auto MOM & Google Sheets sync.</div>
    <div class="row">
      <input id="mid" placeholder="Zoom Meeting ID (e.g. 81549111740)" />
      <input id="pwd" placeholder="Passcode (optional)" />
      <input id="bname" value="Cruz Scribe" placeholder="Bot Name" />
    </div>
    <div class="row">
      <button id="joinBtn" class="btn-join" onclick="joinMeeting()">Join Meeting</button>
      <button id="leaveBtn" class="btn-leave" onclick="leaveMeeting()" disabled>Disconnect & Sync</button>
    </div>
    <div id="statusBadge" class="status">DISCONNECTED</div>
    <pre id="logBox">Ready.</pre>
  </div>
  <script>
    let _pollTimer = null;
    function startPolling() {
      if (_pollTimer) return;
      _pollTimer = setInterval(poll, 1500);
    }
    function stopPolling() {
      if (_pollTimer) {
        clearInterval(_pollTimer);
        _pollTimer = null;
      }
    }
    async function joinMeeting() {
      const meeting_id = document.getElementById('mid').value;
      const passcode = document.getElementById('pwd').value;
      const bot_name = document.getElementById('bname').value;
      const res = await fetch('/api/join', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({meeting_id, passcode, bot_name})
      });
      if (!res.ok) {
        const err = await res.json();
        alert(err.detail || 'Failed to start bot');
        return;
      }
      startPolling();
      poll();
    }
    async function leaveMeeting() {
      await fetch('/api/leave', {method: 'POST'});
      startPolling();
      poll();
    }
    async function poll() {
      try {
        const res = await fetch('/api/status');
        const data = await res.json();
        document.getElementById('statusBadge').textContent = data.status;
        document.getElementById('joinBtn').disabled = data.running;
        document.getElementById('leaveBtn').disabled = !data.running;
        const box = document.getElementById('logBox');
        if (data.logs && data.logs.length) {
          box.textContent = data.logs.join('\n');
          box.scrollTop = box.scrollHeight;
        }
        if (!data.running && data.status === 'DISCONNECTED') {
          stopPolling();
        } else {
          startPolling();
        }
      } catch (e) {}
    }
    poll();
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return DASHBOARD_HTML
