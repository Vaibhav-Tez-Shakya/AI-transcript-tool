"""Zoom OAuth sign-in for Cruz Scribe using PKCE (public client): opens the Zoom sign-in page,
catches the redirect on 127.0.0.1, exchanges the code for tokens, and stores them encrypted with Windows (DPAPI).

No client secret is used. Tokens are never printed or logged; only expiry times are shown.
"""

import base64
import ctypes
import hashlib
import json
import secrets
import time
import urllib.parse
import urllib.request
import webbrowser
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from transcribe import ROOT

REDIRECT_HOST = "127.0.0.1"
REDIRECT_PORT = 8765
REDIRECT_URI = f"http://{REDIRECT_HOST}:{REDIRECT_PORT}/callback"
AUTHORIZE_URL = "https://zoom.us/oauth/authorize"
TOKEN_URL = "https://zoom.us/oauth/token"
TOKEN_FILE = ROOT / "data" / "zoom_tokens.bin"


# ---- Windows encryption (DPAPI): only your Windows account can decrypt the file ----

class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _run_dpapi(func, data):
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()
    if not func(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise ctypes.WinError()
    result = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    ctypes.windll.kernel32.LocalFree(out_blob.pbData)
    return result


def protect(data: bytes) -> bytes:
    return _run_dpapi(ctypes.windll.crypt32.CryptProtectData, data)


def unprotect(data: bytes) -> bytes:
    return _run_dpapi(ctypes.windll.crypt32.CryptUnprotectData, data)


# ---- Token storage ----

def save_tokens(tokens: dict):
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    record = dict(tokens)
    record["expires_at"] = int(time.time()) + int(tokens.get("expires_in", 3600))
    TOKEN_FILE.write_bytes(protect(json.dumps(record).encode("utf-8")))


def load_tokens() -> dict:
    if not TOKEN_FILE.exists():
        raise FileNotFoundError("No Zoom sign-in saved yet. Run this file to sign in.")
    return json.loads(unprotect(TOKEN_FILE.read_bytes()).decode("utf-8"))


# ---- PKCE ----

def make_pkce_pair():
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


# ---- Zoom token requests (public client: no secret) ----

def _token_request(client_id, fields):
    body = urllib.parse.urlencode({"client_id": client_id, **fields}).encode("ascii")
    request = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def exchange_code(client_id, code, verifier):
    return _token_request(client_id, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
    })


def refresh_tokens(client_id):
    """Gets a new access token. Zoom issues a new refresh token each time, and the newest one must be kept."""
    saved = load_tokens()
    tokens = _token_request(client_id, {
        "grant_type": "refresh_token",
        "refresh_token": saved["refresh_token"],
    })
    save_tokens(tokens)
    return tokens


# ---- OBF token (on-behalf-of) for joining a meeting outside the app's account ----

OBF_URL = "https://api.zoom.us/v2/users/me/token"


def get_access_token(client_id):
    """Returns a valid access token, refreshing it first if it expires within a minute."""
    tokens = load_tokens()
    if tokens.get("expires_at", 0) - time.time() < 60:
        tokens = refresh_tokens(client_id)
    return tokens["access_token"]


def request_obf_token(client_id, meeting_number):
    """Asks Zoom for an OBF token for one meeting. The token is short-lived and single-use,
    so request it right before joining, and never store it.

    Zoom issues it only if the signed-in person is invited to the meeting, and is actively in it.
    """
    access_token = get_access_token(client_id)
    query = urllib.parse.urlencode({"type": "onbehalf", "meeting_id": meeting_number})
    request = urllib.request.Request(
        f"{OBF_URL}?{query}",
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))["token"]
    except urllib.error.HTTPError as error:
        # Zoom's error body explains the cause. It never contains the token itself.
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Zoom refused the OBF token request (HTTP {error.code}): {detail}") from None


# ---- ZAK token (host token): lets the bot start a meeting as its host, without the host present ----

ZAK_URL = "https://api.zoom.us/v2/users/me/token?type=zak"


def request_zak_token(client_id):
    """Asks Zoom for the signed-in user's ZAK token. The ZAK belongs to the meeting host's account, so it works
    only for meetings that this signed-in user hosts. Like the OBF token, it's requested right before use and never stored."""
    access_token = get_access_token(client_id)
    request = urllib.request.Request(ZAK_URL, headers={"Authorization": f"Bearer {access_token}"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))["token"]
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Zoom refused the ZAK token request (HTTP {error.code}): {detail}") from None


# ---- Sign-in: local callback listener ----

class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return

        params = urllib.parse.parse_qs(parsed.query)
        self.server.received = {
            "code": params.get("code", [""])[0],
            "state": params.get("state", [""])[0],
            "error": params.get("error", [""])[0],
        }
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write("<p>Cruz Scribe is connected. You can close this window.</p>".encode("utf-8"))

    def log_message(self, format, *args):
        pass  # keep the code and state out of the console log


def sign_in(client_id, timeout_seconds=300):
    state = secrets.token_urlsafe(24)
    verifier, challenge = make_pkce_pair()
    query = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    server = HTTPServer((REDIRECT_HOST, REDIRECT_PORT), _CallbackHandler)
    server.timeout = timeout_seconds
    server.received = None

    print("Opening the Zoom sign-in page in your browser...")
    webbrowser.open(f"{AUTHORIZE_URL}?{query}")
    server.handle_request()  # one request only: the redirect from Zoom
    server.server_close()

    received = server.received
    if not received:
        raise TimeoutError("No response from Zoom. Try again.")
    if received["error"]:
        raise RuntimeError(f"Zoom sign-in was refused: {received['error']}")
    if received["state"] != state:
        raise RuntimeError("Sign-in state did not match. Try again.")

    tokens = exchange_code(client_id, received["code"], verifier)
    save_tokens(tokens)
    return tokens


def read_env():
    values = {}
    for line in (ROOT / "config" / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def main():
    client_id = read_env().get("ZOOM_PUBLIC_CLIENT_ID", "")
    if not client_id or client_id.startswith("paste_"):
        raise SystemExit("Add ZOOM_PUBLIC_CLIENT_ID to config\\.env first (the Public client ID from Zoom)")
    tokens = sign_in(client_id)
    expires = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + int(tokens.get("expires_in", 3600))))
    print(f"Signed in. Tokens saved to data\\zoom_tokens.bin (encrypted). Access token expires about {expires}.")


if __name__ == "__main__":
    main()
