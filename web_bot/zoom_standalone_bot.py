"""
Cruz Scribe - Autonomous Zoom Web Client Bot & In-Meeting AI Assistant
- Stealth Chromium launch with 48kHz native-aligned WebAudio mixer & silent WAV clock
- Live RGB green-border + center-badge active speaker detection from Zoom DOM
- Permanent attendee retention & sub-second runtime Google Sheets synchronization
"""

import os
import re
import sys
import time
import base64
import queue
import logging
import threading
import difflib
from collections import deque
from typing import Optional, Callable, List
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from web_bot.tts_engine import VoiceEngine
from web_bot.audio_listener import DualAudioListener
import web_bot.intelligence as intelligence
from web_bot.intelligence import answer_question, answer_meeting_question, prewarm_ollama
from web_bot.cruz_sheets import GoogleSheetSync

load_dotenv()
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", ".env"))

# Name shown for the speech picked up by this PC's microphone. Each person sets their own
# HOST_MIC_NAME in config\.env. If it is not set, the mic is labelled "Room Mic".
HOST_MIC_NAME = os.getenv("HOST_MIC_NAME", "").strip()

# === Console Hygiene & Stream Setup ===
import sys
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
for _noisy in ["httpx", "httpcore", "groq", "urllib3", "google_genai"]:
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger("ZoomStandaloneBot")



SILENCE_WAV = os.path.abspath(os.path.join(os.path.dirname(__file__), "silence.wav"))

# Approved consent announcement (legal-approved wording, see config/settings.example.json).
# Spoken to the meeting every time the bot is admitted, before it starts listening.
CONSENT_ANNOUNCEMENT = "Cruz Scribe is recording and transcribing this meeting. Ask me by name if you have a question."

class ZoomStandaloneBot:
    def __init__(
        self,
        meeting_id: str,
        passcode: str = "",
        bot_name: str = "Cruz Scribe",
        on_connect: Optional[Callable] = None,
        on_disconnect: Optional[Callable] = None,
        on_participants_callback: Optional[Callable] = None,
        on_remote_audio: Optional[Callable[[bytes], None]] = None
    ):
        self.meeting_id = meeting_id.replace(" ", "").replace("-", "")
        self.passcode = passcode
        self.bot_name = bot_name
        self.on_connect = on_connect
        self.on_disconnect = on_disconnect
        self.on_participants_callback = on_participants_callback
        self.on_remote_audio = on_remote_audio

        self.is_connected = False
        self.is_running = False
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None

        self.known_participants: List[str] = []
        self._speaker_lock = threading.Lock()
        self._speaker_timeline = deque(maxlen=80)
        self._latest_active_speaker: Optional[str] = None
        self._thread: Optional[threading.Thread] = None
        self.action_queue = queue.Queue()

    def start(self):
        self.is_running = True
        self._thread = threading.Thread(target=self._run_browser, daemon=True)
        self._thread.start()

    def _handle_browser_audio_b64(self, b64_pcm: str):
        """Receives 16kHz mono int16 PCM from in-browser WebRTC/WebAudio capture."""
        if not self.on_remote_audio or not b64_pcm:
            return
        try:
            self.on_remote_audio(base64.b64decode(b64_pcm))
        except Exception as e:
            logger.debug(f"Browser audio decode note: {e}")

    def stop(self):
        # Run once: stop() is called from the STOP handler and again from the shutdown block.
        if getattr(self, "_stop_started", False):
            return
        self._stop_started = True
        logger.info("Stopping Cruz Scribe Zoom Web Bot...")
        self.is_running = False
        self.action_queue.put(("STOP", None))
        if self._thread and self._thread.is_alive():
            if threading.current_thread() != self._thread:
                self._thread.join(timeout=8)

    def play_pcm_into_meeting(self, pcm_bytes: bytes, sample_rate: int = 16000):
        """Pushes raw PCM audio directly into Zoom WebRTC stream so all attendees hear it."""
        b64_audio = base64.b64encode(pcm_bytes).decode("ascii")
        self.action_queue.put(("BROADCAST_AUDIO", (b64_audio, sample_rate)))

    def stop_pcm_in_meeting(self):
        """Immediately stops all playing audio in the Zoom WebRTC stream."""
        temp_items = []
        try:
            while not self.action_queue.empty():
                item = self.action_queue.get_nowait()
                if item[0] != "BROADCAST_AUDIO":
                    temp_items.append(item)
                self.action_queue.task_done()
        except Exception:
            pass
        for item in temp_items:
            self.action_queue.put(item)
        self.action_queue.put(("STOP_AUDIO", None))

    def send_chat_message(self, text: str):
        """Queues a non-blocking Zoom Meeting Chat status message."""
        if not text or not self.is_running:
            return
        self.action_queue.put(("SEND_CHAT", text))

    def get_known_participants(self) -> List[str]:
        return list(self.known_participants)

    def _scan_participants(self):
        if not self.page or self.page.is_closed():
            return
        try:
            now_scan = time.time()
            if not hasattr(self, "_last_part_reopen"):
                self._last_part_reopen = 0.0
            panel_open = self.page.evaluate("""() => {
                const items = document.querySelectorAll(".participants-item__display-name, .participants-ul li, [class*='participants-item'], [class*='participants-list'] [role='listitem']");
                if (items.length >= 1) return true;
                if (document.querySelector("button[aria-label*='Participants' i][aria-expanded='true'], [aria-label*='close the participants' i], [aria-label*='hide participants' i], [class*='participants-header']")) {
                    return true;
                }
                if (document.querySelector("[class*='participants-wrapper'], [class*='participant-list'], [aria-label*='participants list' i]")) {
                    return true;
                }
                const rPane = document.querySelector("#wc-container-right, aside, [role='complementary']");
                if (rPane && rPane.offsetWidth > 80 && /participants\\s*(?:\\(\\d+\\))?/i.test(rPane.innerText || "")) {
                    return true;
                }
                if (/\\bparticipants\\s*\\(\\d+\\)/i.test(document.body.innerText || "")) {
                    return true;
                }
                return false;
            }""")
            reopen_cd = 45.0 if len(self.known_participants) >= 2 else 15.0
            if not panel_open and (now_scan - self._last_part_reopen > reopen_cd):
                try:
                    self._last_part_reopen = now_scan
                    self.page.mouse.move(400, 350)
                    time.sleep(0.25)
                    pbtn = self.page.locator("button[aria-label*='Participants' i], button:has-text('Participants'), [role='button'][aria-label*='Participants' i]").first
                    if pbtn.is_visible(timeout=500):
                        lbl = (pbtn.get_attribute("aria-label") or "").lower()
                        exp = (pbtn.get_attribute("aria-expanded") or "").lower()
                        if exp != "true" and "close" not in lbl and "hide" not in lbl:
                            pbtn.click()
                            logger.info("Opened Zoom Participants panel.")
                            time.sleep(0.35)
                except Exception:
                    pass

            found = self.page.evaluate("""() => {
                const results = [];
                const badWords = [
                    'cruz scribe', 'you', 'joining', 'connecting', 'reconnecting', 'waiting', 'leaving',
                    'loading', 'admit', 'view', 'record', 'reactions', 'captions', 'show captions',
                    'more options', 'audio settings', 'video settings', 'gallery', 'speaker view',
                    'join a breakout', 'breakout rooms', 'mute', 'unmute',
                    'ask all to unmute', 'ask to unmute', 'participants', 'share', 'react', 'chat',
                    'leave', 'audio', 'video', 'more', 'innovation cell', 'host', 'co-host',
                    'in this meeting', 'invite', 'mute all', 'raise hand', 'lower hand', 'spotlight',
                    'search', 'rename', 'stop video', 'start video', 'security', 'apps', 'notes'
                ];

                // Scroll container to force virtualized list items to load
                try {
                    const scrollers = document.querySelectorAll(".participants-ul, [class*='participants-list'], [class*='participants-wrapper'], #wc-container-right, [role='list']");
                    for (const sc of scrollers) {
                        if (sc && sc.scrollHeight > sc.clientHeight) {
                            sc.scrollTop = sc.scrollHeight;
                        }
                    }
                } catch(_) {}

                const cleanCandidate = (str) => {
                    if (!str) return null;
                    let s = str.trim();
                    s = s.replace(/[\\(\\[](?:host|co-host|me|guest|you|muted|unmuted)[^\\)\\]]*[\\)\\]]/gi, '').trim();
                    s = s.replace(/\\s*,\\s*(?:host|co-host|me|guest|you|muted|unmuted).*$/gi, '').trim();
                    if (s.length < 2 || s.length > 40) return null;
                    if (/^[A-Z]{1,3}$/.test(s) && !/^(OM|AJ|RJ|PK|SK|AK|RK|VK|DK)$/.test(s)) return null;
                    const low = s.toLowerCase().replace(/[.\\u2026]+$/, '').trim();
                    if (!low || badWords.some(b => low === b || low.startsWith(b + ' '))) return null;
                    if (/^\\d+$/.test(s) || /^\\(\\d+\\)$/.test(s)) return null;
                    return s;
                };

                const selectors = [
                    ".participants-item__display-name",
                    "span[class*='display-name']",
                    "[class*='participants-item'] span",
                    "[class*='participants-item'] [class*='name']",
                    "[class*='participants-list'] [role='listitem'] span",
                    "[class*='participants-list'] [role='listitem']",
                    "#wc-container-right [role='listitem'] span",
                    "#wc-container-right [role='listitem']",
                    ".video-avatar__avatar-title",
                    "[class*='avatar-title']",
                    "[class*='video-avatar__name']",
                    "[class*='footer__name']",
                    "[class*='name-tag']"
                ];
                for (const sel of selectors) {
                    for (const el of document.querySelectorAll(sel)) {
                        const raw = el.innerText ? el.innerText.trim() : '';
                        if (raw) {
                            for (const line of raw.split('\\n')) {
                                const cand = cleanCandidate(line);
                                if (cand && !results.includes(cand)) results.push(cand);
                            }
                        }
                        const aria = el.getAttribute('aria-label');
                        if (aria) {
                            const candAria = cleanCandidate(aria);
                            if (candAria && !results.includes(candAria)) results.push(candAria);
                        }
                    }
                }
                return results;
            }""")
            if found:
                added = False
                for n in found:
                    if n not in self.known_participants:
                        self.known_participants.append(n)
                        logger.info(f"Detected meeting participant: {n}")
                        added = True
                if added and self.on_participants_callback:
                    self.on_participants_callback(list(self.known_participants))
        except Exception:
            pass

    def get_active_speaker_name(self, at_epoch: Optional[float] = None) -> Optional[str]:
        """Thread-safe lookup from browser-polled timeline (never calls Playwright from audio thread)."""
        with self._speaker_lock:
            if at_epoch is not None and self._speaker_timeline:
                best_name = None
                best_diff = 1.8
                for ts, name in reversed(self._speaker_timeline):
                    diff = abs(ts - at_epoch)
                    if name and diff < best_diff:
                        best_diff = diff
                        best_name = name
                if best_name:
                    return best_name
            return self._latest_active_speaker

    def get_speaker_for_span(self, start_epoch: float, end_epoch: float) -> Optional[str]:
        """Center-weighted, UI-lag-compensated speaker attribution with flicker filtering & overlap tagging."""
        with self._speaker_lock:
            if not self._speaker_timeline:
                return self._latest_active_speaker
            end_t = max(start_epoch, end_epoch)
            dur = max(0.2, end_t - start_epoch)
            mid_lo = start_epoch + 0.2 * dur
            mid_hi = start_epoch + 0.8 * dur

            # Zoom active-speaker UI border typically lags speech onset/offset by ~150-300ms
            lo = start_epoch + 0.05
            hi = end_t + 0.35
            samples = [(ts, name) for ts, name in self._speaker_timeline if name and lo <= ts <= hi]
            if not samples:
                lo_fb = start_epoch - 0.15
                samples = [(ts, name) for ts, name in self._speaker_timeline if name and lo_fb <= ts <= hi]

            if samples:
                votes = {}
                counts = {}
                last_ts = {}
                for ts, name in samples:
                    w = 1.8 if (mid_lo <= ts <= mid_hi) else 1.0
                    votes[name] = votes.get(name, 0.0) + w
                    counts[name] = counts.get(name, 0) + 1
                    last_ts[name] = ts

                # Drop 1-sample noise flickers when another speaker has >=3 samples
                max_cnt = max(counts.values())
                if len(votes) > 1 and max_cnt >= 3:
                    filtered = {n: v for n, v in votes.items() if counts[n] > 1}
                    if filtered:
                        votes = filtered

                ranked = sorted(votes.keys(), key=lambda n: (votes[n], last_ts[n]), reverse=True)
                if len(ranked) >= 2:
                    s1, s2 = ranked[0], ranked[1]
                    total_v = sum(votes.values())
                    if counts[s2] >= 3 and total_v > 0 and (votes[s2] / total_v) >= 0.35:
                        return f"{s1} / {s2}"
                return ranked[0]
        return self.get_active_speaker_name(at_epoch=(start_epoch + max(start_epoch, end_epoch)) / 2.0)

    def _poll_active_speaker_browser(self) -> Optional[str]:
        """Must ONLY run on the browser owner thread (_run_browser)."""
        if not self.page or self.page.is_closed():
            return None
        try:
            name = self.page.evaluate("""() => {
                const ignore = [
                    'cruz scribe', 'you', 'joining', 'connecting', 'reconnecting',
                    'waiting', 'leaving', 'join a breakout', 'mute', 'unmute', 'host', 'co-host',
                    'participants', 'chat', 'leave'
                ];
                const cleanName = (raw) => {
                    if (!raw) return null;
                    let firstLine = raw.trim().split('\\n')[0].trim();
                    firstLine = firstLine.replace(/\\s*\\((?:host|co-host|me|guest)[^)]*\\)\\s*$/i, '').trim();
                    if (firstLine.length < 2 || firstLine.length > 40) return null;
                    if (/^[A-Z]{1,3}$/.test(firstLine) && !/^(OM|AJ|RJ|PK|SK|AK|RK|VK|DK)$/.test(firstLine)) return null;
                    const norm = firstLine.toLowerCase().replace(/[.\u2026]+$/, '').trim();
                    if (!norm || ignore.some(x => norm === x || norm.startsWith(x + ' ') || norm.includes('joining') || norm.includes('cruz scribe'))) return null;
                    if (/^\\d+$/.test(firstLine)) return null;
                    return firstLine;
                };

                const isActiveBorder = (colorStr) => {
                    if (!colorStr) return false;
                    const m = colorStr.match(/rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)/i);
                    if (!m) return false;
                    const r = parseInt(m[1]), g = parseInt(m[2]), b = parseInt(m[3]);
                    const isGreen = (g >= 120 && g > r + 25 && g > b + 25);
                    const isGold = (r >= 180 && g >= 150 && b <= 90);
                    return isGreen || isGold;
                };

                // 1. Participants panel talking-mic rows (iterate all matches so ignored host/bot rows don't mask remote speakers)
                const talkingMics = document.querySelectorAll("[class*='mic--speaking'], [aria-label*='speaking' i], [class*='audio-icon-talking']");
                for (const tm of talkingMics) {
                    const item = tm.closest("[class*='participants-item'], [class*='item']");
                    if (item) {
                        const nameEl = item.querySelector("[class*='display-name'], [class*='name']");
                        const c = cleanName(nameEl ? nameEl.innerText : null);
                        if (c) return c;
                    }
                }

                // 2. Leaf video tiles with active-speaker border/classes (pick smallest single-name tile)
                let bestTileCandidate = null;
                let bestTileArea = Infinity;
                for (const el of document.querySelectorAll("div, section, li")) {
                    const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
                    const s = window.getComputedStyle(el);
                    const hasCls = cls.includes('active-speaker') || cls.includes('speaker-active') || cls.includes('speaking');
                    if (hasCls || isActiveBorder(s.borderColor) || isActiveBorder(s.borderTopColor) || isActiveBorder(s.outlineColor) || isActiveBorder(s.boxShadow)) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width > 80 && rect.height > 50) {
                            const nameEls = el.querySelectorAll("[class*='display-name'], [class*='avatar-title'], [class*='name-tag'], [class*='footer__name'], [class*='name'], [class*='title']");
                            const uniqueNames = new Set();
                            let lastCand = null;
                            for (const ne of nameEls) {
                                const c = cleanName(ne.innerText);
                                if (c) { uniqueNames.add(c); lastCand = c; }
                            }
                            if (uniqueNames.size === 0) {
                                const c = cleanName(el.innerText);
                                if (c) { uniqueNames.add(c); lastCand = c; }
                            }
                            if (uniqueNames.size === 1 && lastCand) {
                                const area = rect.width * rect.height;
                                if (area < bestTileArea) {
                                    bestTileArea = area;
                                    bestTileCandidate = lastCand;
                                }
                            }
                        }
                    }
                }
                if (bestTileCandidate) return bestTileCandidate;

                // 3. Center video active speaker badge
                const centerBadges = document.querySelectorAll("[class*='active-speaker'], [class*='speaker-name'], [class*='single-view'] [class*='name'], [class*='single-view'] [class*='title']");
                for (const el of centerBadges) {
                    const c = cleanName(el.innerText);
                    if (c) return c;
                }

                // 4. Fallback: if exactly one remote participant is unmuted in Participants panel
                const unmutedRemote = [];
                for (const item of document.querySelectorAll("[class*='participants-item']")) {
                    const nameEl = item.querySelector("[class*='display-name'], [class*='name']");
                    const cname = cleanName(nameEl ? nameEl.innerText : null);
                    if (!cname) continue;
                    const mutedEl = item.querySelector("[class*='muted'], [aria-label*='muted' i]");
                    const unmuteIcon = item.querySelector("[aria-label*='mute ' i], [aria-label*='unmuted' i]");
                    if (!mutedEl || unmuteIcon) {
                        if (!unmutedRemote.includes(cname)) unmutedRemote.push(cname);
                    }
                }
                if (unmutedRemote.length === 1) return unmutedRemote[0];

                return null;
            }""")
            with self._speaker_lock:
                if name:
                    self._latest_active_speaker = name
                    self._speaker_timeline.append((time.time(), name))
                    if name not in self.known_participants:
                        self.known_participants.append(name)
                        logger.info(f"Detected meeting participant: {name}")
                        if self.on_participants_callback:
                            self.on_participants_callback(list(self.known_participants))
                elif self._speaker_timeline and (time.time() - self._speaker_timeline[-1][0] > 2.0):
                    self._latest_active_speaker = None
            return name
        except Exception:
            return None

    def _ensure_audio_joined_and_unmuted(self, allow_join: bool = True) -> bool:
        if not self.page or self.page.is_closed():
            return False
        try:
            # Wake Zoom bottom toolbar if auto-hidden
            self.page.mouse.move(400, 680)
            time.sleep(0.2)

            live_dests = 0
            try:
                live_dests = int(self.page.evaluate(
                    "() => (window._zoomAudioDests || []).filter(d => d && d.stream && d.stream.getAudioTracks()[0] && d.stream.getAudioTracks()[0].readyState === 'live').length"
                ) or 0)
            except Exception:
                pass

            need_join = allow_join or (live_dests == 0)

            # 1. First priority: If a modal popup with "Join Audio by Computer" is visible,
            # click it ONCE and wait for WebRTC audio peer connection to establish cleanly.
            modal_selectors = [
                "button:has-text('Join Audio by Computer')",
                "[role='button']:has-text('Join Audio by Computer')",
                "button:has-text('Join Computer Audio')",
                "button:has-text('Use Computer Audio')",
                "button:has-text('Computer Audio')",
                "button.join-audio-by-voip",
            ]
            def _click_computer_audio_modal() -> bool:
                for m_sel in modal_selectors:
                    try:
                        btn = self.page.locator(m_sel).first
                        if btn.is_visible(timeout=250):
                            btn.click()
                            logger.info(f"Clicked Zoom computer audio connect button: {m_sel}")
                            time.sleep(1.5)
                            return True
                    except Exception:
                        pass
                return False

            clicked_modal = _click_computer_audio_modal() if need_join else False

            # 2. Second priority: If no modal was open, click toolbar "Join Audio" ONCE to trigger the modal,
            # then immediately check the Computer Audio modal again!
            if not clicked_modal and need_join:
                toolbar_selectors = [
                    "button:has-text('Join Audio')",
                    "button[aria-label*='Join Audio' i]",
                ]
                for tb_sel in toolbar_selectors:
                    try:
                        btn = self.page.locator(tb_sel).first
                        if btn.is_visible(timeout=250):
                            btn.click()
                            logger.info(f"Clicked Zoom toolbar Join Audio button: {tb_sel}")
                            time.sleep(0.8)
                            _click_computer_audio_modal()
                            break
                    except Exception:
                        pass

            # Unmute mic if muted, and verify whether audio is now unmuted ("Mute" shown)
            state = self.page.evaluate("""() => {
                const btns = document.querySelectorAll("button, [role='button']");
                for (const b of btns) {
                    const txt = (b.innerText || "").trim().toLowerCase();
                    const lbl = (b.getAttribute("aria-label") || "").trim().toLowerCase();
                    if (!txt && !lbl) continue;
                    if (lbl.includes("unmute all") || lbl.includes("ask") || lbl.includes("currently unmuted")) continue;
                    if (txt === "unmute" || /\\bunmute\\b/.test(lbl)) {
                        b.click();
                        return "unmuted_click";
                    }
                }
                for (const b of btns) {
                    const txt = (b.innerText || "").trim().toLowerCase();
                    const lbl = (b.getAttribute("aria-label") || "").trim().toLowerCase();
                    if (lbl.includes("mute all")) continue;
                    if (txt === "mute" || lbl.startsWith("mute my microphone") || lbl.startsWith("mute audio")) {
                        return "already_unmuted";
                    }
                }
                return "unknown";
            }""")
            try:
                live_dests = int(self.page.evaluate(
                    "() => (window._zoomAudioDests || []).filter(d => d && d.stream && d.stream.getAudioTracks()[0] && d.stream.getAudioTracks()[0].readyState === 'live').length"
                ) or 0)
            except Exception:
                pass
            if state == "unmuted_click":
                logger.info(f"Cruz Scribe microphone unmuted in Zoom UI! (liveDests={live_dests})")
            return (state in ("unmuted_click", "already_unmuted")) and (live_dests >= 1)
        except Exception:
            return False

    def _handle_breakout_room_ui(self, page_text: str = "") -> str:
        """Auto-accepts Zoom Breakout Room invite modals and detects room transitions.
        Returns 'joined_modal', 'transitioning', or 'idle'. Must run on browser thread."""
        if not self.page or self.page.is_closed():
            return "idle"
        try:
            low = (page_text or "").lower()
            if any(k in low for k in (
                "joining breakout", "moving you to", "returning to main session",
                "leaving breakout", "breakout room is closing",
            )):
                return "transitioning"

            clicked = self.page.evaluate("""() => {
                // 1. Check Breakout Room invitation modal / dialog
                const dialogs = document.querySelectorAll(".zm-modal, [role='dialog'], [class*='breakout' i], [class*='modal' i]");
                for (const dlg of dialogs) {
                    const dtxt = (dlg.innerText || "").toLowerCase();
                    if (!dtxt.includes("breakout")) continue;
                    const btns = dlg.querySelectorAll("button, [role='button']");
                    for (const b of btns) {
                        const btxt = (b.innerText || "").trim().toLowerCase();
                        const blbl = (b.getAttribute("aria-label") || "").trim().toLowerCase();
                        if (btxt === "join" || btxt.includes("join breakout") || blbl.includes("join breakout")) {
                            if (!b.disabled && b.offsetParent !== null) {
                                b.click();
                                return "joined_modal";
                            }
                        }
                    }
                }
                // 2. Fallback: standalone Join Breakout Room button if popup collapsed
                const allBtns = document.querySelectorAll("button, [role='button']");
                for (const b of allBtns) {
                    const btxt = (b.innerText || "").trim().toLowerCase();
                    const blbl = (b.getAttribute("aria-label") || "").trim().toLowerCase();
                    if ((btxt === "join breakout room" || blbl === "join breakout room") && !b.disabled && b.offsetParent !== null) {
                        b.click();
                        return "joined_modal";
                    }
                }
                return "idle";
            }""")
            return clicked or "idle"
        except Exception:
            return "idle"

    def _send_zoom_chat_ui(self, message: str) -> bool:
        """Sends a short status message into the Zoom Web Client Chat panel."""
        if not message or not self.page or self.page.is_closed():
            return False
        try:
            def _find_and_send() -> bool:
                targets = [self.page]
                try:
                    for fr in self.page.frames:
                        if fr not in targets:
                            targets.append(fr)
                except Exception:
                    pass
                for tgt in targets:
                    try:
                        loc = tgt.locator(
                            'div.chat-box__chat-textarea [contenteditable="true"], '
                            'textarea[placeholder*="message" i], '
                            '[contenteditable="true"][aria-label*="chat" i], '
                            '[contenteditable="true"][data-placeholder*="message" i], '
                            '[role="textbox"][aria-label*="message" i]'
                        ).first
                        if loc.count() > 0 and loc.is_visible():
                            loc.click(timeout=800)
                            loc.fill(message, timeout=800)
                            loc.press("Enter", timeout=800)
                            return True
                    except Exception:
                        pass
                return False

            if _find_and_send():
                logger.info(f"[ZoomChat] Sent status: '{message}'")
                return True

            # Chat panel might be closed: click the Zoom toolbar Chat button and retry
            open_chat_js = """() => {
                for (const b of document.querySelectorAll("button, [role='button']")) {
                    const t = (b.innerText || "").trim().toLowerCase();
                    const l = (b.getAttribute("aria-label") || "").trim().toLowerCase();
                    if (t === "chat" || l === "chat" || l.includes("open the chat") || l.includes("chat panel")) {
                        b.click();
                        return true;
                    }
                }
                return false;
            }"""
            opened = False
            for tgt in [self.page] + list(self.page.frames):
                try:
                    if tgt.evaluate(open_chat_js):
                        opened = True
                        break
                except Exception:
                    pass
            if opened:
                time.sleep(0.3)
                if _find_and_send():
                    logger.info(f"[ZoomChat] Opened panel & sent status: '{message}'")
                    return True
        except Exception as e:
            logger.debug(f"[ZoomChat] Could not send chat status: {e}")
        return False

    def _leave_zoom_ui(self):
        """Clicks Zoom UI 'Leave' -> 'Leave Meeting' so the bot exits immediately instead of lingering as a ghost."""
        if getattr(self, "_left_ui_once", False):
            return
        if not self.page or self.page.is_closed():
            logger.info("[LeaveUI] Skipped: Zoom page already closed.")
            return
        self._left_ui_once = True
        try:
            self.page.mouse.move(640, 680)
            time.sleep(0.35)

            def _js_click_in_frames(js_code: str) -> bool:
                targets = [self.page]
                try:
                    for fr in self.page.frames:
                        if fr not in targets:
                            targets.append(fr)
                except Exception:
                    pass
                for tgt in targets:
                    try:
                        if tgt.evaluate(js_code):
                            return True
                    except Exception:
                        pass
                return False

            leave_js = """() => {
                for (const b of document.querySelectorAll("button, [role='button']")) {
                    const t = (b.innerText || "").trim().toLowerCase();
                    const l = (b.getAttribute("aria-label") || "").trim().toLowerCase();
                    if (t === "leave" || t === "leave room" || l === "leave" || l.includes("leave meeting") || l.includes("leave breakout")) {
                        b.click();
                        return true;
                    }
                }
                return false;
            }"""
            leave_clicked = False
            for _ in range(5):
                if _js_click_in_frames(leave_js):
                    leave_clicked = True
                    break
                time.sleep(0.25)

            if not leave_clicked:
                logger.warning("[LeaveUI] Could not find 'Leave' button in Zoom UI.")
                return

            confirm_js = """() => {
                for (const b of document.querySelectorAll("button, [role='button']")) {
                    const t = (b.innerText || "").trim().toLowerCase();
                    const l = (b.getAttribute("aria-label") || "").trim().toLowerCase();
                    if (t === "leave meeting" || l === "leave meeting") {
                        b.click();
                        return true;
                    }
                }
                return false;
            }"""
            confirm_clicked = False
            for _ in range(6):
                time.sleep(0.25)
                if _js_click_in_frames(confirm_js):
                    confirm_clicked = True
                    break

            time.sleep(0.8)
            logger.info(f"[LeaveUI] Clicked Zoom UI Leave (leave={leave_clicked}, confirm_meeting={confirm_clicked}).")
        except Exception as e:
            logger.warning(f"[LeaveUI] Zoom UI Leave click error: {e}")

    def _run_browser(self):
        intentional_exit = False
        rejoin_attempts = 0
        max_rejoin_attempts = 3
        rejoin_backoffs = [3, 6, 10]

        try:
            while self.is_running and not intentional_exit:
                need_rejoin = False
                try:
                    with sync_playwright() as p:
                        self.playwright = p
                        zoom_headless = os.getenv("ZOOM_HEADLESS", "true").strip().lower() in ("1", "true", "yes", "on")
                        if rejoin_attempts > 0:
                            logger.info(f"[AutoRejoin] Launching Zoom Web Client for rejoin attempt {rejoin_attempts}/{max_rejoin_attempts} (headless={zoom_headless})...")
                        else:
                            logger.info(f"Launching Zoom Web Client (headless={zoom_headless})...")

                        chrome_args = [
                            "--disable-blink-features=AutomationControlled",
                            "--use-fake-ui-for-media-stream",
                            "--use-fake-device-for-media-stream",
                            "--autoplay-policy=no-user-gesture-required",
                            "--no-sandbox",
                            "--disable-infobars",
                        ]
                        if os.path.exists(SILENCE_WAV):
                            chrome_args.append(f"--use-file-for-fake-audio-capture={SILENCE_WAV}")

                        self.browser = p.chromium.launch(
                            headless=zoom_headless,
                            ignore_default_args=["--enable-automation"],
                            args=chrome_args
                        )
                        self.context = self.browser.new_context(
                            permissions=["microphone", "camera"],
                            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                            viewport={"width": 1280, "height": 720},
                            locale="en-US"
                        )
                        try:
                            self.context.grant_permissions(["microphone", "camera"], origin="https://app.zoom.us")
                        except Exception:
                            pass
                        self.page = self.context.new_page()
                        if self.on_remote_audio:
                            try:
                                self.page.expose_function("_cruzPushRemoteAudio", self._handle_browser_audio_b64)
                            except Exception as exp_err:
                                logger.warning(f"[BrowserAudio] expose_function note: {exp_err}")

                        # Log any Zoom WebAudio errors in console for visibility
                        self.page.on("console", lambda msg: logger.warning(f"[Browser:{msg.type}] {msg.text}") if ("audiomixer" in msg.text.lower() or "cruz" in msg.text.lower() or msg.type == "error") else None)

                        # Stealth + 48kHz OS-Rate WebAudio Mixer Bridge
                        self.page.add_init_script("""
                            // 1. Stealth anti-bot masks
                            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                            window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){}, app: {} };

                            // Hide "fake" word in device labels so Zoom anti-bot treats mic as normal Windows hardware
                            if (navigator.mediaDevices && navigator.mediaDevices.enumerateDevices) {
                                const origEnum = navigator.mediaDevices.enumerateDevices.bind(navigator.mediaDevices);
                                navigator.mediaDevices.enumerateDevices = async () => {
                                    const devs = await origEnum();
                                    return devs
                                        .filter(d => d.kind !== "videoinput")
                                        .map(d => {
                                            const label = d.kind === "audioinput" ? "Microphone (Realtek(R) Audio)" : "Speakers (Realtek(R) Audio)";
                                            return new Proxy(d, {
                                                get(target, prop) {
                                                    if (prop === "label") return label;
                                                    if (prop === "toJSON") return () => ({ deviceId: target.deviceId, kind: target.kind, label: label, groupId: target.groupId });
                                                    const val = Reflect.get(target, prop);
                                                    return typeof val === "function" ? val.bind(target) : val;
                                                }
                                            });
                                        });
                                };
                            }

                            // 2. Native-Rate WebAudio Multi-Destination Mixer + Track Consumer Tracking + Remote Capture
                            window._zoomAudioCtx = null;
                            window._zoomAudioDests = [];
                            window._activeSources = [];
                            window._zoomAnalyser = null;
                            window._zoomRtcSenders = [];
                            window._zoomConsumedTracks = 0;
                            window._cruzRtcRemoteCount = 0;
                            window._cruzTapMap = new WeakMap();

                            function _cruzGetTapForCtx(ctx) {
                                if (!ctx) return null;
                                if (window._cruzTapMap.has(ctx)) return window._cruzTapMap.get(ctx);
                                try {
                                    const tapGain = ctx.createGain();
                                    tapGain.gain.value = 1.0;
                                    const proc = ctx.createScriptProcessor(4096, 1, 1);
                                    const muteSink = ctx.createGain();
                                    muteSink.gain.value = 0.0;
                                    muteSink._cruzInternalSink = true;
                                    proc._cruzInternalSink = true;

                                    let acc = [];
                                    proc.onaudioprocess = (ev) => {
                                        if (typeof window._cruzPushRemoteAudio !== "function") return;
                                        const inp = ev.inputBuffer.getChannelData(0);
                                        const sr = ctx.sampleRate || 48000;
                                        const ratio = sr / 16000;
                                        for (let i = 0; i < inp.length; i += ratio) {
                                            const idx = Math.floor(i);
                                            const s = Math.max(-1, Math.min(1, inp[idx] || 0));
                                            acc.push(s < 0 ? s * 0x8000 : s * 0x7FFF);
                                        }
                                        while (acc.length >= 1024) {
                                            const chunk = new Int16Array(acc.splice(0, 1024));
                                            const u8 = new Uint8Array(chunk.buffer);
                                            let bin = "";
                                            for (let j = 0; j < u8.length; j++) bin += String.fromCharCode(u8[j]);
                                            try { window._cruzPushRemoteAudio(btoa(bin)); } catch(_) {}
                                        }
                                    };
                                    tapGain.connect(proc);
                                    proc.connect(muteSink);
                                    muteSink.connect(ctx.destination);
                                    window._cruzTapMap.set(ctx, tapGain);
                                    return tapGain;
                                } catch (e) {
                                    return null;
                                }
                            }

                            function _cruzAttachRemoteTrack(track) {
                                if (!track || track.kind !== "audio" || track._cruzCaptured) return;
                                track._cruzCaptured = true;
                                window._cruzRtcRemoteCount += 1;
                                try {
                                    if (!window._zoomAudioCtx) {
                                        window._zoomAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
                                    }
                                    if (window._zoomAudioCtx.state === "suspended") {
                                        window._zoomAudioCtx.resume().catch(() => {});
                                    }
                                    const ms = new MediaStream([track]);
                                    const src = window._zoomAudioCtx.createMediaStreamSource(ms);
                                    const tap = _cruzGetTapForCtx(window._zoomAudioCtx);
                                    if (tap) src.connect(tap);
                                } catch(_) {}
                            }

                            // Monitor whether Zoom actually attaches our track to RTCPeerConnection or AudioContext
                            // Keep window.RTCPeerConnection constructor 100% native so static methods (e.g. generateCertificate) never break!
                            if (window.RTCPeerConnection) {
                                const rtcProto = window.RTCPeerConnection.prototype;
                                function _hookPcTracks(pc) {
                                    if (!pc || pc._cruzTrackHooked) return;
                                    pc._cruzTrackHooked = true;
                                    pc.addEventListener("track", (ev) => {
                                        if (ev && ev.track && ev.track.kind === "audio") _cruzAttachRemoteTrack(ev.track);
                                    });
                                    try {
                                        if (typeof pc.getReceivers === "function") {
                                            for (const r of pc.getReceivers()) {
                                                if (r && r.track && r.track.kind === "audio") _cruzAttachRemoteTrack(r.track);
                                            }
                                        }
                                    } catch(_) {}
                                }
                                const origAddTrack = rtcProto.addTrack;
                                rtcProto.addTrack = function(track, ...streams) {
                                    if (track && track.kind === "audio") {
                                        window._zoomConsumedTracks += 1;
                                        window._zoomRtcSenders.push(this);
                                    }
                                    _hookPcTracks(this);
                                    return origAddTrack.apply(this, [track, ...streams]);
                                };
                                const origSetRemote = rtcProto.setRemoteDescription;
                                if (origSetRemote) {
                                    rtcProto.setRemoteDescription = function(desc) {
                                        _hookPcTracks(this);
                                        return origSetRemote.call(this, desc);
                                    };
                                }
                            }
                            if (window.AudioNode && window.AudioNode.prototype.connect) {
                                const origConnect = AudioNode.prototype.connect;
                                AudioNode.prototype.connect = function(dest, ...rest) {
                                    try {
                                        if (dest && this.context && dest === this.context.destination && !this._cruzInternalSink && window._cruzRtcRemoteCount === 0) {
                                            const tap = _cruzGetTapForCtx(this.context);
                                            if (tap && this !== tap) origConnect.call(this, tap);
                                        }
                                    } catch(_) {}
                                    return origConnect.apply(this, [dest, ...rest]);
                                };
                            }
                            if (window.AudioContext) {
                                const origCreateMSS = AudioContext.prototype.createMediaStreamSource;
                                AudioContext.prototype.createMediaStreamSource = function(ms) {
                                    if (ms && ms.getAudioTracks && ms.getAudioTracks().some(t => t._isCruzBridge)) {
                                        window._zoomConsumedTracks += 1;
                                    }
                                    return origCreateMSS.call(this, ms);
                                };
                            }

                            const origGetUserMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
                            navigator.mediaDevices.getUserMedia = async (constraints) => {
                                let nativeStream;
                                try {
                                    nativeStream = await origGetUserMedia(constraints || { audio: true });
                                } catch (err) {
                                    try {
                                        nativeStream = await origGetUserMedia({ audio: true, video: false });
                                    } catch (e2) {
                                        nativeStream = await origGetUserMedia({ audio: true });
                                    }
                                }
                                const nativeTracks = nativeStream.getAudioTracks();
                                if (!nativeTracks || nativeTracks.length === 0) {
                                    return nativeStream;
                                }
                                const nativeTrack = nativeTracks[0];
                                const nativeSettings = nativeTrack ? nativeTrack.getSettings() : { deviceId: "default", channelCount: 1 };

                                try {
                                    if (!window._zoomAudioCtx) {
                                        window._zoomAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
                                    }
                                    if (!window._zoomAnalyser) {
                                        window._zoomAnalyser = window._zoomAudioCtx.createAnalyser();
                                        window._zoomAnalyser.fftSize = 256;
                                    }
                                    if (window._zoomAudioCtx.state === 'suspended') {
                                        await window._zoomAudioCtx.resume();
                                    }

                                    // Fresh MediaStreamDestination per getUserMedia so probe .stop() never kills meeting audio!
                                    const dest = window._zoomAudioCtx.createMediaStreamDestination();
                                    const micSource = window._zoomAudioCtx.createMediaStreamSource(nativeStream);
                                    micSource.connect(dest);
                                    if (window._zoomAnalyser) {
                                        try { micSource.connect(window._zoomAnalyser); } catch(_) {}
                                    }

                                    const outStream = dest.stream;
                                    const outTrack = outStream.getAudioTracks()[0];
                                    if (outTrack) {
                                        outTrack._isCruzBridge = true;
                                        const origSettings = outTrack.getSettings.bind(outTrack);
                                        outTrack.getSettings = () => Object.assign({}, origSettings(), nativeSettings);
                                        try {
                                            Object.defineProperty(outTrack, 'label', { get: () => "Microphone (Realtek(R) Audio)" });
                                        } catch(_) {}
                                    }

                                    // Prune ended destinations & register this live destination
                                    window._zoomAudioDests = window._zoomAudioDests.filter(d => {
                                        const tr = d.stream.getAudioTracks()[0];
                                        return tr && tr.readyState === "live";
                                    });
                                    window._zoomAudioDests.push(dest);
                                    return outStream;
                                } catch (e) {
                                    console.error("AudioMixer bridge fallback:", e);
                                    return nativeStream;
                                }
                            };

                            window.playPcmIntoZoom = async function(base64Pcm, sampleRate = 16000) {
                                try {
                                    if (!window._zoomAudioCtx) {
                                        window._zoomAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
                                    }
                                    if (window._zoomAudioCtx.state === 'suspended') {
                                        await window._zoomAudioCtx.resume();
                                    }
                                    window._zoomAudioDests = window._zoomAudioDests.filter(d => {
                                        const tr = d.stream.getAudioTracks()[0];
                                        return tr && tr.readyState === "live";
                                    });

                                    const binary = atob(base64Pcm);
                                    const len = binary.length;
                                    const bytes = new Uint8Array(len);
                                    for (let i = 0; i < len; i++) bytes[i] = binary.charCodeAt(i);
                                    const int16 = new Int16Array(bytes.buffer);
                                    const float32 = new Float32Array(int16.length);
                                    for (let i = 0; i < int16.length; i++) float32[i] = int16[i] / 32768.0;

                                    const buffer = window._zoomAudioCtx.createBuffer(1, float32.length, sampleRate);
                                    buffer.copyToChannel(float32, 0);

                                    const source = window._zoomAudioCtx.createBufferSource();
                                    source.buffer = buffer;
                                    const gainNode = window._zoomAudioCtx.createGain ? window._zoomAudioCtx.createGain() : null;
                                    const outNode = gainNode || source;
                                    if (gainNode) {
                                        gainNode.gain.value = 0.72;
                                        source.connect(gainNode);
                                    }
                                    for (const d of window._zoomAudioDests) {
                                        outNode.connect(d);
                                    }
                                    if (window._zoomAnalyser) outNode.connect(window._zoomAnalyser);

                                    // Prevent GC while playing
                                    window._activeSources.push(source);
                                    source.onended = () => {
                                        window._activeSources = window._activeSources.filter(s => s !== source);
                                    };
                                    source.start();

                                    const errBanner = (document.body.innerText || "").includes("Your microphone is not working");
                                    return {
                                        ok: true,
                                        samples: float32.length,
                                        liveDests: window._zoomAudioDests.length,
                                        consumed: window._zoomConsumedTracks,
                                        micErrorBanner: errBanner,
                                        ctxRate: window._zoomAudioCtx.sampleRate,
                                        state: window._zoomAudioCtx.state
                                    };
                                } catch (err) {
                                    console.error("playPcmIntoZoom error:", err);
                                    return { ok: false, error: String(err) };
                                }
                            };

                            window.stopZoomAudio = function() {
                                try {
                                    if (window._activeSources) {
                                        for (const s of window._activeSources) {
                                            try { s.stop(); } catch(_) {}
                                        }
                                        window._activeSources = [];
                                    }
                                    return true;
                                } catch (e) {
                                    return false;
                                }
                            };
                        """)

                        join_url = f"https://app.zoom.us/wc/join/{self.meeting_id}"
                        logger.info(f"Navigating to Zoom meeting: {join_url}")
                        for nav_try in range(2):
                            try:
                                self.page.goto(join_url, wait_until="domcontentloaded", timeout=45000)
                                break
                            except Exception as nav_err:
                                if nav_try == 1 or not self.is_running:
                                    raise nav_err
                                logger.warning(f"Zoom navigation retry ({nav_try + 1}/2): {nav_err}")
                                time.sleep(1.0)

                        try:
                            cookie_btn = self.page.locator("#onetrust-accept-btn-handler, button:has-text('Accept All')").first
                            if cookie_btn.is_visible(timeout=3000):
                                cookie_btn.click()
                        except Exception:
                            pass

                        name_input = self.page.locator("input#input-for-name, input[name='inputname'], input[placeholder*='name' i]").first
                        name_input.wait_for(state="visible", timeout=45000)
                        name_input.fill("")
                        name_input.fill(self.bot_name)
                        time.sleep(0.5)

                        if self.passcode:
                            try:
                                pwd_input = self.page.locator("input#input-for-pwd, input[name='inputpwd']").first
                                if pwd_input.is_visible(timeout=2000):
                                    pwd_input.fill(self.passcode)
                            except Exception:
                                pass

                        try:
                            join_btn = self.page.locator("button.preview-join-button, button#joinBtn, button:has-text('Join')").first
                            join_btn.click()
                        except Exception as e:
                            logger.warning(f"Join button note: {e}")

                        logger.info("Join button clicked. Waiting for host admission...")

                        start_wait = time.time()
                        last_wait_diag = start_wait
                        waiting_announced = False
                        connecting_announced = False
                        in_meeting = False

                        leave_loc = self.page.locator("button:has-text('Leave'), button[aria-label*='Leave' i], .footer-button__leave-btn")
                        audio_loc = self.page.locator("button:has-text('Join Audio'), button[aria-label*='Join Audio' i], button:has-text('Mute'), button[aria-label*='Mute' i], button:has-text('Unmute'), button[aria-label*='Unmute' i], button.join-audio-by-voip")
                        part_loc = self.page.locator("button:has-text('Participants'), button[aria-label*='Participants' i], button:has-text('Share'), button[aria-label*='Share' i]")
                        video_loc = self.page.locator("#wc-container-left, .video-avatar__avatar-title, [class*='speaker-active'], .gallery-video")

                        while self.is_running and (time.time() - start_wait < 300):
                            try:
                                body_txt = self.page.inner_text("body").lower()
                                is_waiting = any(w in body_txt for w in ("waiting for the host", "host will let you in", "waiting room", "please wait"))
                                is_connecting = any(w in body_txt for w in ("connecting...", "joining meeting...", "joining..."))

                                if is_waiting and not waiting_announced:
                                    logger.info("Cruz Scribe is in Zoom Waiting Room. Waiting for host to admit...")
                                    waiting_announced = True
                                elif is_connecting and not connecting_announced:
                                    logger.info("Connecting to Zoom meeting session... Please wait.")
                                    connecting_announced = True
                                elif not is_waiting and not is_connecting and (time.time() - last_wait_diag >= 10.0):
                                    last_wait_diag = time.time()
                                    snippet = " ".join(body_txt.split())[:160]
                                    if snippet:
                                        logger.info(f"[Join Wait] Zoom screen text: '{snippet}'")

                                has_leave = leave_loc.first.is_visible(timeout=300)
                                has_audio = audio_loc.first.is_visible(timeout=300)
                                has_part = part_loc.first.is_visible(timeout=300)
                                has_video = video_loc.first.is_visible(timeout=300)

                                if has_leave and (has_audio or has_part or has_video) and not is_waiting and not is_connecting:
                                    time.sleep(1.0)
                                    in_meeting = True
                                    break
                            except Exception:
                                pass
                            time.sleep(0.8)

                        if not in_meeting:
                            if self.is_running:
                                logger.error("Timed out waiting for host admission.")
                            else:
                                logger.info("Cancelled while waiting for host admission.")
                            intentional_exit = True
                            self.stop()
                            return

                        rejoin_attempts = 0
                        logger.info("Cruz Scribe has successfully entered the meeting.")
                        self.is_connected = True

                        # Join Computer Audio + verify unmuted before speaking intro (up to 15 attempts)
                        for attempt in range(15):
                            # Click a Join Audio button only on the first attempt; later attempts just check the mute state.
                            if self._ensure_audio_joined_and_unmuted(allow_join=(attempt == 0)):
                                break
                            time.sleep(1.0)

                        # Wait for Zoom WebRTC audio destination & track attachment before greeting
                        for _ in range(12):
                            try:
                                if self.page.evaluate("() => (window._zoomConsumedTracks || 0) >= 1 && (window._zoomAudioDests || []).length >= 1"):
                                    break
                            except Exception:
                                pass
                            time.sleep(0.5)
                        time.sleep(1.5)

                        # Let _scan_participants open Participants panel once cleanly
                        self._scan_participants()

                        if self.on_connect:
                            def _run_on_connect():
                                try:
                                    self.on_connect()
                                except Exception as e:
                                    logger.error(f"Error in on_connect callback: {e}")
                            threading.Thread(target=_run_on_connect, daemon=True).start()

                        last_part_check = 0
                        last_spk_check = 0
                        last_end_check = 0
                        disconnect_banner_since = 0.0
                        in_breakout_transition = False
                        breakout_transition_since = 0.0
                        while self.is_running:
                            if not self.page or self.page.is_closed():
                                logger.warning("[AutoRejoin] Zoom browser page closed unexpectedly.")
                                need_rejoin = True
                                break

                            now_t = time.time()
                            if now_t - last_spk_check > 0.15:
                                last_spk_check = now_t
                                self._poll_active_speaker_browser()

                            if now_t - last_part_check > 2.5:
                                last_part_check = now_t
                                self._scan_participants()

                            if now_t - last_end_check > 1.5:
                                last_end_check = now_t
                                try:
                                    page_text = self.page.inner_text("body").lower()
                                    if "this meeting has been ended by host" in page_text or "you have been removed" in page_text:
                                        logger.info("Meeting ended by host.")
                                        intentional_exit = True
                                        break

                                    bo_state = self._handle_breakout_room_ui(page_text)
                                    if bo_state == "joined_modal":
                                        logger.info("[Breakout] Auto-accepted Breakout Room invitation! Transitioning...")
                                        in_breakout_transition = True
                                        breakout_transition_since = now_t
                                        disconnect_banner_since = 0.0
                                    elif bo_state == "transitioning":
                                        if not in_breakout_transition:
                                            logger.info("[Breakout] Room transition detected; pausing disconnect guard.")
                                            breakout_transition_since = now_t
                                        in_breakout_transition = True
                                        disconnect_banner_since = 0.0
                                    elif in_breakout_transition and (now_t - breakout_transition_since >= 3.0):
                                        in_breakout_transition = False
                                        logger.info("[Breakout] Room transition complete — re-syncing audio & participants...")
                                        for bo_try in range(4):
                                            if self._ensure_audio_joined_and_unmuted(allow_join=(bo_try == 0)):
                                                break
                                            time.sleep(0.8)
                                        with self._speaker_lock:
                                            self._speaker_timeline.clear()
                                            self._latest_active_speaker = None
                                        self._last_part_reopen = 0.0
                                        self._scan_participants()

                                    net_drop = (not in_breakout_transition) and any(
                                        msg in page_text
                                        for msg in (
                                            "lost connection",
                                            "cannot connect to the meeting",
                                            "failed to connect",
                                            "unable to connect",
                                            "reconnecting...",
                                        )
                                    )
                                    if net_drop:
                                        if disconnect_banner_since == 0.0:
                                            disconnect_banner_since = now_t
                                        elif now_t - disconnect_banner_since >= 20.0:
                                            logger.warning("[AutoRejoin] Zoom connection lost for >20s — triggering auto-rejoin...")
                                            need_rejoin = True
                                            break
                                    else:
                                        disconnect_banner_since = 0.0
                                except Exception:
                                    pass

                            try:
                                action, data = self.action_queue.get(timeout=0.2)
                                if action == "STOP":
                                    intentional_exit = True
                                    break
                                elif action == "STOP_AUDIO":
                                    if not self.is_running or not self.page or self.page.is_closed():
                                        need_rejoin = self.is_running and not intentional_exit
                                        break
                                    try:
                                        self.page.evaluate("() => window.stopZoomAudio && window.stopZoomAudio()")
                                        logger.info("[AudioBroadcast] Stopped Zoom WebRTC audio playback.")
                                    except Exception as stop_e:
                                        logger.debug(f"Audio stop evaluate note: {stop_e}")
                                elif action == "BROADCAST_AUDIO":
                                    if not self.is_running or not self.page or self.page.is_closed():
                                        need_rejoin = self.is_running and not intentional_exit
                                        break
                                    for _bc_try in range(3):
                                        if self._ensure_audio_joined_and_unmuted(allow_join=True):
                                            break
                                        time.sleep(0.8)
                                    b64_pcm, srate = data
                                    res = self.page.evaluate("([b, s]) => window.playPcmIntoZoom(b, s)", [b64_pcm, srate])
                                    logger.info(f"[AudioBroadcast] Injected into Zoom WebRTC -> {res}")
                                elif action == "SEND_CHAT":
                                    if self.is_running and self.page and not self.page.is_closed():
                                        self._send_zoom_chat_ui(str(data or ""))
                            except queue.Empty:
                                continue
                            except Exception as e:
                                logger.error(f"Action loop error: {e}")

                        if intentional_exit or not self.is_running:
                            self._leave_zoom_ui()

                except Exception as e:
                    logger.error(f"Browser runtime error: {e}")
                    if self.is_running and not intentional_exit:
                        need_rejoin = True
                finally:
                    self.is_connected = False
                    if self.browser:
                        try:
                            self.browser.close()
                        except Exception:
                            pass
                        self.browser = None
                        self.page = None

                if intentional_exit or not self.is_running or not need_rejoin:
                    break

                rejoin_attempts += 1
                if rejoin_attempts > max_rejoin_attempts:
                    logger.error(f"[AutoRejoin] Exceeded max rejoin attempts ({max_rejoin_attempts}). Exiting cleanly.")
                    break

                wait_s = rejoin_backoffs[min(rejoin_attempts - 1, len(rejoin_backoffs) - 1)]
                logger.info(f"[AutoRejoin] Waiting {wait_s}s before rejoin attempt {rejoin_attempts}/{max_rejoin_attempts}...")
                for _ in range(wait_s * 5):
                    if not self.is_running or intentional_exit:
                        break
                    time.sleep(0.2)
        finally:
            self.is_connected = False
            logger.info("Cruz Scribe Zoom session ended.")
            if self.on_disconnect:
                try:
                    self.on_disconnect()
                except Exception as e:
                    logger.error(f"Disconnect callback failed: {e}", exc_info=True)

TRAILING_INCOMPLETE_WORDS = {
    "am", "is", "are", "was", "were", "be", "being", "been",
    "that", "to", "with", "because", "so", "and", "or", "but",
    "if", "about", "for", "from", "at", "by", "of", "in", "on", "as",
    "between", "regarding", "among", "around", "during", "inside", "within", "after", "before", "since", "until",
    "currently", "actually", "basically", "like", "just", "my", "our",
    "your", "their", "his", "her", "its", "the", "a", "an", "this", "these", "those",
    "what", "who", "which", "how", "whose", "where", "tell", "discussing",
    "ki", "aur", "ya", "toh", "me", "mein", "par", "pe", "se", "ko", "ke", "ka", "kya", "kyunki", "isliye", "bhi", "beech", "baare"
}

INCOMPLETE_PREAMBLES = (
    "can you tell me", "could you tell me", "tell me", "can you explain",
    "explain me", "can you summarize", "summarize me", "i want to ask",
    "i want to know", "can you give me", "give me", "what was", "what were",
    "what did", "what about", "how many times", "tell what", "tell me what",
    "asking about", "bata sakte ho", "batao ki", "bata do ki", "kya chal raha tha",
    "kya discuss hua", "can you tell", "could you tell", "was discussing",
    "were discussing", "discussed and", "and what", "give me a detailed description of",
    "detailed description of", "description of", "can you give me a description of",
    "give me a summary of", "can you give me a summary of",
    "discussion between", "conversation between", "talk between", "talking about", "told you about"
)

BARE_GREETINGS = {
    "hey cruz", "cruz", "cruz scribe", "hello cruz", "hi cruz", "ok cruz",
    "hey cruz scribe", "hello cruz scribe", "ok cruz scribe", "kruz", "kruzkaya",
    "hey cruzkaya", "hey kruz", "hello kruz", "cruise", "cruise scribe", "hello cruise", "hey cruise", "cruisecrate", "alloscribe", "scribe", "hey scribe",
    "hello cruisecribe", "cruisecribe", "hello crews", "hi groose", "groose", "hello cruz ferbolo", "hello cruz bono ferre",
    "hello chris scribe", "chris scribe", "hello cruise cry", "cruise cry", "cruise grip", "cruz grip", "a cruz", "anti gravity", "antigravity"
}

def _classify_turn(text: str) -> tuple[str, float]:
    """Classifies conversational turn and returns (status, adaptive_silence_wait)."""
    clean = re.sub(r"[^\w\s]", "", text).lower().strip()
    words = clean.split()
    if not words:
        return ("INCOMPLETE", 1.5)

    q_words = {
        "who", "what", "where", "when", "why", "how", "kaun", "kya", "kab", "kahan", "kaise",
        "can", "could", "would", "tell", "summarize", "summary", "explain", "count", "give",
        "recap", "repeat", "batao", "bataiye", "bolo", "kisko", "kitna", "kitne"
    }

    # Check bare greeting (strictly 1 or 2 words, or exact match in BARE_GREETINGS)
    is_greeting = (clean in BARE_GREETINGS) or (len(words) <= 2 and any(w in clean for w in ["cruz", "scribe", "kruz", "antigravity"]))
    if is_greeting:
        has_q = any(w in words for w in q_words)
        if not has_q:
            return ("BARE_GREETING", 3.5)

    # Check trailing incomplete words (e.g. "is", "are", "and", "what", "who", "discussing", "that")
    if words[-1] in TRAILING_INCOMPLETE_WORDS:
        # Exceptions where trailing preposition forms a complete idiomatic verb (e.g. "going on", "moving on")
        if words[-1] == "on" and len(words) >= 2 and words[-2] in ("going", "moving", "working", "passed", "carrying"):
            pass
        else:
            # Grant generous 1.5s formulation pause so questions like "Who is... [Ghost in this meeting]" aren't cut mid-sentence
            wait_t = 1.6 if len(words) <= 5 else 1.2
            return ("INCOMPLETE", wait_t)

    # Check incomplete preambles (e.g. "can you tell me", "what Yash was discussing")
    if any(clean.endswith(pe) for pe in INCOMPLETE_PREAMBLES):
        return ("INCOMPLETE", 1.4)

    raw = text.strip()
    if raw.endswith(",") or raw.endswith("...") or raw.endswith("-") or raw.endswith(":"):
        return ("INCOMPLETE", 1.2)

    # Explicit question ending (immediate ultra-fast response: 100ms)
    if raw.endswith("?"):
        return ("COMPLETE", 0.1)

    # Complete sentence ending with period
    if raw.endswith(".") and len(words) >= 3:
        return ("COMPLETE", 0.15)

    # Fast endpointing for questions with clear intent (who/what/how/tell me/Sabre/kaisa/batao):
    if _has_question_or_command_intent(text) and len(words) >= 3:
        return ("COMPLETE", 0.2)

    # Queries without final punctuation: snappy 400ms check for continuation chunk
    return ("INCOMPLETE", 0.4)

def _has_question_or_command_intent(text: str) -> bool:
    """Checks whether an utterance expresses a genuine question, inquiry, or command in English or Hindi."""
    if not text:
        return False
    # Inverted Spanish question mark or lone punctuation is not a valid question
    if "¿" in text:
        return False
    low = text.lower()
    clean = re.sub(r"[^a-zA-Z0-9\s]", " ", low).strip()
    words = [w for w in clean.split() if w]
    if not words:
        return False
    if "?" in text and len(words) >= 2:
        return True

    # Question pronouns and command imperatives anywhere in the sentence
    universal_intent_words = {
        "what", "who", "why", "how", "when", "where", "which", "whose", "whom",
        "tell", "explain", "explained", "summarize", "summarized", "recap", "repeat", "repeated", "clarify", "clarified", "describe", "described",
        "give", "summary", "status", "update", "updates", "detail", "details", "elaborate", "participants", "notes",
        # Hindi/Hinglish question & command words
        "kya", "kaun", "kaise", "kaisa", "kaisi", "kab", "kahan", "kitne", "kitna", "kyun",
        "batao", "bataiye", "samjhao", "bolo", "sunao"
    }
    # Ignore 1st-person declarative phrases ("I will tell you", "let me tell") that are not commands to Cruz
    if re.search(r"\b(?:i\s+will\s+tell|i['’]?ll\s+tell|let\s+me\s+tell|tell\s+(?:him|her|them))\b", low):
        return False
    if any(w in universal_intent_words for w in words):
        return True

    # Auxiliary verbs only indicate a question when starting the sentence (e.g. "Is the...", "Can you...")
    leading_aux_words = {
        "can", "could", "would", "will", "should", "is", "are", "do", "does", "did", "have", "has"
    }
    if words[0] in leading_aux_words and len(words) >= 3:
        # "are" at start of Hinglish sentences is usually Hindi "अरे" ("are usane...", "are bhai..."), not English "Are you..."
        if words[0] == "are" and words[1] not in ("you", "we", "they", "there", "these", "those", "all", "any", "the", "participants"):
            return False
        return True

    return False

def _has_substantive_query(text: str) -> bool:
    """Verifies that an utterance contains actual question content beyond mere wake words and preambles."""
    clean = re.sub(r"[^\w\s]", " ", text.lower()).strip()
    wakes = (
        "cruz scribe", "hey cruz", "ok cruz", "hello cruz", "hi cruz",
        "cruz", "kruz", "krooz", "cruise scribe", "cruise", "crew scribe", "cruise grip", "cruz grip"
    )
    for w in wakes:
        clean = re.sub(r"\b" + re.escape(w) + r"\b", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()

    preambles = (
        "can you please tell us", "can you please tell me", "can you please tell",
        "can you please", "could you please", "can you tell us", "can you tell me",
        "tell us", "tell me", "i am asking you", "i am asking", "please tell us",
        "please tell me", "please give me", "give us", "give me", "batao ki",
        "bata do ki", "bataiye ki", "oh nice", "okay nice", "so tell me", "what are you",
        "thank you so much", "thank you very much", "thank you", "thanks a lot", "thanks",
        "that helps", "that is helpful", "good job", "great job", "perfect thank you",
        "shukriya", "dhanyawad", "i said", "i just said", "i was saying", "what just",
        "tell me that", "tell us that"
    )
    for p in preambles:
        clean = re.sub(r"\b" + re.escape(p) + r"\b", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()

    # Direct questions about bot capabilities / identity (e.g. "what do you do", "who are you", "what can you do")
    if any(q in clean for q in ("what do you do", "what can you do", "who are you", "how do you work", "help me", "how are you", "are you there", "are you listening", "can you hear me")):
        return True

    stopwords = {
        "a", "an", "the", "in", "on", "of", "to", "for", "ki", "ke", "ka", "ko", "hai",
        "aur", "ya", "so", "thank", "thanks", "you", "that", "this", "helps", "good", "great", "ok", "me", "us"
    }
    words = [w for w in clean.split() if len(w) > 1 and w not in stopwords]
    if len(words) < 2:
        return False

    # Discard non-substantive fragments that are merely generic interrogatives or trailing verbs (e.g. "what ran", "what have", "what was")
    generic_question_fragments = {
        "what", "who", "why", "how", "when", "where", "which", "is", "was", "are", "were",
        "did", "do", "does", "have", "has", "had", "will", "would", "can", "could", "should", "been",
        "ran", "kya", "kaun", "tha", "thi", "hai", "just"
    }
    substantive_tokens = [w for w in words if w not in generic_question_fragments and len(w) >= 3]
    if not substantive_tokens:
        return False

    # Guard trailing preambles when the utterance does NOT end in '?'
    # (e.g. "...give me a detailed description of" or "Hey Cruz who is" left uncompleted)
    if not text.strip().endswith("?"):
        raw_clean = re.sub(r"[^\w\s]", " ", text.lower()).strip()
        raw_words = raw_clean.split()
        if raw_words and (raw_words[-1] in TRAILING_INCOMPLETE_WORDS or raw_words[-1] in {
            "of", "about", "for", "to", "with", "if", "the", "a", "an", "at", "by", "from",
            "ki", "ka", "ke", "ko", "se", "is", "are", "was", "were", "who", "what"
        }):
            return False
        trailing_incompletes = (
            "detailed description of", "description of", "summary of",
            "talking about", "discussing about", "tell me that", "tell us that",
            "who is", "what is", "tell me who is", "tell me what is"
        )
        if any(raw_clean.endswith(ti) for ti in trailing_incompletes):
            return False

    return True

STOP_COMMAND_PATTERN = re.compile(
    r"\b(?:"
    r"cruz[,\s]+stop|"
    r"stop[,\s]+cruz|"
    r"cruz[,\s]+quiet|"
    r"quiet[,\s]+cruz|"
    r"cruz[,\s]+hold[,\s]*on|"
    r"hold[,\s]*on[,\s]+cruz|"
    r"cruz[,\s]+please[,\s]+be[,\s]+quiet|"
    r"stop[,\s]+speaking[,\s]+cruz|"
    r"cruz[,\s]+shut[,\s]*up|"
    r"shut[,\s]*up[,\s]+cruz|"
    r"cruz[,\s]+chup|"
    r"chup[,\s]+cruz|"
    r"cruz[,\s]+chup[,\s]+raho|"
    r"cruz[,\s]+chup[,\s]+ho[,\s]+jao|"
    r"stop[,\s]+talking[,\s]+cruz|"
    r"cruz[,\s]+stop[,\s]+talking|"
    r"cruz[,\s]+pause|"
    r"pause[,\s]+cruz|"
    r"cruz[,\s]+shutup|"
    r"shutup[,\s]+cruz"
    r")\b",
    re.IGNORECASE
)

def _is_explicit_bot_query(text: str, onset_epoch=None, cooldown_until=0.0, *args, **kwargs) -> bool:
    clean = re.sub(r"[^a-zA-Z0-9\s]", " ", text.lower()).strip()
    words = [w for w in clean.split() if w]
    if not words:
        return False

    if any(fp in clean for fp in ("school scribe", "santa cruz", "ted cruz")):
        return False

    # 3rd-person reference exclusion (talking about Cruz Scribe rather than addressing it)
    # e.g., "transfer that to the Cruz Scribe", "I will send this to Cruz Scribe", "talking about Cruz Scribe"
    third_person_patterns = [
        r"\b(?:transfer|send|forward|give|hand|share)\s+(?:\w+\s+){0,3}to\s+(?:the\s+)?(?:cruz|cruise|crew|cross)\s*(?:scribe)?\b",
        r"\b(?:talk(?:ing)?|spoke|speak(?:ing)?|ask(?:ing)?)\s+(?:about|with|to)\s+(?:the\s+)?(?:cruz|cruise|crew|cross)\s*(?:scribe)?\b",
        r"\b(?:about|regarding|for)\s+(?:the\s+)?(?:cruz|cruise|crew|cross)\s*(?:scribe)?\b",
        r"\b(?:cruz\s+scribe|cruise\s+scribe)\s+(?:is|will|would|can|should|was|has)\s+(?:taking|take|record|recording|join|joining|work|working)\b",
        r"\bto\s+(?:the\s+)?(?:cruz\s+scribe|cruise\s+scribe|cross\s+scribe)\b",
        r"\b(?:g\s+)?(?:cruz|cruise|kruz)\s+(?:bola|ne\s+bola|kahega|kaha)\b",
        r"\b(?:cruz|cruise|kruz)\s+(?:se|ko|par|pe)\s+(?:baat|pooch|puch|bol|bata)\b",
        r"\b(?:cruz|cruise|kruz)\s+(?:se|ko)\b",
        # Document/file object references (e.g. "that Scribe file", "send the Scribe doc", "Scribe link")
        r"\b(?:that|this|the|a|an|my|your|send|share|get|want|access)\s+(?:\w+\s+){0,3}scribe\s+(?:file|files|doc|document|link|repo|code|script|batch|work)\b",
        r"\bscribe\s+(?:file|files|doc|document|link|repo|code|script|batch)\b",
        # Casual conversational speculation (e.g. "Yeah. Maybe Cruz.", "Probably Cruz.")
        r"\b(?:maybe|perhaps|probably|likely)\s+(?:cruz|scribe)\b",
        r"\byeah\s+maybe\s+(?:cruz|scribe)\b",
    ]
    if any(re.search(pat, clean) for pat in third_person_patterns):
        # Allow only if there is ALSO an explicit question mark or strong direct query word
        direct_command = any(w in ("what", "who", "how", "why", "when", "where", "summarize", "recap", "repeat", "explain", "count", "list") for w in words[:4])
        if not direct_command and "?" not in text:
            return False

    strong_wakes = {"cruz", "crooz", "krooz", "kruz", "kruze", "crus", "cruez", "krus", "antigravity", "kruzkaya", "cruzkaya"}
    soft_wakes = {"cruise", "cruze", "cruse", "crewz", "crews", "croos", "scrybe", "chris"}
    compound_wakes = {"cruisecribe", "crewscribe", "cruzscribe", "crosscribe", "kruzescribe", "croozscribe", "chrisscribe", "cruisecry", "cruisegrip", "cruzgrip", "antigravity", "kruzkaya", "cruzkaya"}
    address_or_query = {
        "hey", "hi", "hello", "ok", "okay", "yo", "what", "who", "how", "why",
        "when", "where", "which", "summarize", "summary", "recap", "repeat",
        "tell", "can", "could", "explain", "count", "list", "give", "ask"
    }

    has_compound = any(w in compound_wakes for w in words) or any(
        p in clean for p in ("cruz scribe", "cruise scribe", "crew scribe", "cross scribe", "cruisecribe", "crewscribe", "cruzscribe", "crosscribe", "chris scribe", "cruise cry", "cruise grip", "cruz grip", "anti gravity", "antigravity")
    )
    has_strong = any(w in strong_wakes for w in words)
    has_soft = any(w in soft_wakes for w in words) and (
        any(w in address_or_query for w in words) or "?" in text
    )
    if ("cruises" in words or "crews" in words) and not any(g in words for g in address_or_query):
        return False

    if onset_epoch is not None and onset_epoch < cooldown_until + 0.6:
        return False
    meeting_explicit_queries = (
        "what are the participants talking about",
        "what are the participants discussing",
        "who are the participants of this meeting",
        "who are the participants in this meeting",
        "who is in this meeting",
        "who are in this meeting",
        "give me a summary of this meeting",
        "give me a summary of the meeting",
        "summarize this meeting",
        "can you summarize this meeting",
        "what is the summary of this meeting",
        "meeting summary",
        "what has been discussed in this meeting",
        "what did we discuss in this meeting",
    )
    if any(meq in clean for meq in meeting_explicit_queries):
        return True

    # The bot's name must open the sentence (within the first 3 words). A mention in the middle
    # of a conversation ("we just said Cruz's name") does not trigger an answer.
    lead_words = words[:3]
    lead_text = " ".join(lead_words)
    lead_compound = any(w in compound_wakes for w in lead_words) or any(
        p in lead_text for p in ("cruz scribe", "cruise scribe", "crew scribe", "cross scribe", "cruisecribe", "crewscribe", "cruzscribe", "crosscribe", "chris scribe", "cruise cry", "cruise grip", "cruz grip", "anti gravity", "antigravity")
    )
    lead_strong = any(w in strong_wakes for w in lead_words)
    lead_soft = any(w in soft_wakes for w in lead_words) and (
        any(w in address_or_query for w in words) or "?" in text
    )
    if lead_compound or lead_strong:
        return True
    if lead_soft and len(words) >= 2:
        return True
    return False

def _correct_heard_names(text: str, roster) -> str:
    """Replaces a misheard word with a participant's first name when it is a close match.
    Only names of people in the meeting are used, and only close matches (80%+ similar, 4+ letters),
    so ordinary words are left alone."""
    if not text or not roster:
        return text
    firsts = {}
    for p in roster:
        if not p or "cruz" in p.lower() or "scribe" in p.lower():
            continue
        fn = p.strip().split()[0] if p.strip() else ""
        if len(fn) >= 4:
            firsts[fn.lower()] = fn
    if not firsts:
        return text

    def _fix(match):
        word = match.group(0)
        lw = word.lower()
        if lw in firsts:
            return firsts[lw]
        best, best_ratio = None, 0.0
        for low, proper in firsts.items():
            if abs(len(low) - len(lw)) > 2:
                continue
            ratio = difflib.SequenceMatcher(None, lw, low).ratio()
            if ratio > best_ratio:
                best, best_ratio = proper, ratio
        return best if best and best_ratio >= 0.8 else word

    return re.sub(r"\b[A-Za-z]{4,}\b", _fix, text)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Cruz Scribe Autonomous Zoom Bot")
    parser.add_argument("--meeting-id", "--meeting", dest="meeting_id", type=str, required=True, help="Zoom Meeting ID")
    parser.add_argument("--passcode", type=str, default="", help="Meeting Passcode (leave empty if the meeting has none)")
    parser.add_argument("--bot-name", type=str, default="Cruz Scribe", help="Display Name")
    parser.add_argument("--local-audio", action="store_true", help="Also play bot audio on local speakers")
    parser.add_argument("--voice", type=str, default=os.getenv("CRUZ_VOICE", "en-US-JennyNeural"), help="Neural voice model")
    parser.add_argument("--voice-rate", type=str, default=os.getenv("CRUZ_VOICE_RATE", "+0%"), help="Voice speed rate")
    parser.add_argument("--voice-pitch", type=str, default=os.getenv("CRUZ_VOICE_PITCH", "+0Hz"), help="Voice pitch")
    args = parser.parse_args()

    # Prewarm QA engine (Anthropic client & MCP tools) in background while bot launches Zoom
    threading.Thread(target=intelligence.prewarm_qa_engine, daemon=True, name="QAPrewarmer").start()

    chosen_voice = args.voice or "en-US-AvaMultilingualNeural"
    voice_engine = VoiceEngine(voice=chosen_voice, rate=args.voice_rate, pitch=args.voice_pitch)
    cruz_sheets = GoogleSheetSync()

    # Audit trail: every answer goes to the audit_events table (SQLite) and to the
    # meeting's Google Sheet rows as a "Cruz Scribe" line. The question itself is
    # already a transcript line in the Sheet, so only the answer is added there.
    try:
        import audit_log
        audit_conn = audit_log.connect()
    except Exception as e:
        logger.error(f"Audit log unavailable, answers will not be audited: {e}")
        audit_log = None
        audit_conn = None

    def record_answer_audit(asker, question, answer):
        try:
            if audit_log and audit_conn:
                audit_log.log_event(audit_conn, "answer", cruz_sheets.db_meeting_id, asker, question, answer, None)
        except Exception as e:
            logger.error(f"Audit log write error: {e}")
        try:
            cruz_sheets.record_segments(args.meeting_id, f"Zoom Meeting {args.meeting_id}", [{
                "speaker": "Cruz Scribe",
                "text": answer,
                "start": max(0.0, time.time() - cruz_sheets.meeting_start_epoch),
                "end": max(0.0, time.time() - cruz_sheets.meeting_start_epoch),
            }])
        except Exception as e:
            logger.error(f"Sheet answer write error: {e}")

    transcript_history = []
    bot_ref = [None]
    listener_ref = [None]
    stop_playback_event = threading.Event()

    recent_bot_utterances = deque(maxlen=10)

    def _normalize_echo_str(s: str) -> str:
        s = s.lower().strip()
        return re.sub(r"[^\w\s]", "", s).strip()

    def _is_bot_echo(incoming_text: str) -> bool:
        if not incoming_text:
            return False
        clean_in = _normalize_echo_str(incoming_text)
        if len(clean_in) < 6:
            return False
        in_words = set(clean_in.split())
        is_user_question = bool(re.match(r"^(?:who|what|where|when|why|how|tell|name|list|describe|cruz|hey)\b", clean_in))
        now = time.time()
        for spoken_text, spoken_epoch in list(recent_bot_utterances):
            if now - spoken_epoch > 12.0:
                continue
            clean_spoken = _normalize_echo_str(spoken_text)
            if not clean_spoken:
                continue
            # Substring containment check for substantial phrases
            if (len(clean_in) >= 10 and clean_in in clean_spoken) or (len(clean_spoken) >= 10 and clean_spoken in clean_in):
                return True
            spoken_words = set(clean_spoken.split())
            word_overlap = len(in_words & spoken_words) / max(len(in_words), 1)
            ratio = difflib.SequenceMatcher(None, clean_in, clean_spoken).ratio()
            min_ratio = 0.90 if is_user_question else 0.86
            if ratio >= min_ratio and word_overlap >= 0.65:
                return True
        return False

    def speak_and_broadcast(text: str, source_speaker: Optional[str] = None, *extra_args, **extra_kwargs):
        if not text:
            return
        stop_playback_event.clear()
        recent_bot_utterances.append((text, time.time()))
        logger.info(f"[Cruz Scribe]: {text}")
        t_tts = time.time()
        pcm_bytes = voice_engine.speak_text_to_pcm(text)
        logger.info(f"[timing] voice generated in {time.time() - t_tts:.2f}s")
        if not pcm_bytes:
            return
        if stop_playback_event.is_set():
            logger.info("[Emergency Stop] Playback aborted before start.")
            return
        if listener_ref[0]:
            listener_ref[0].set_bot_speaking(True)
        try:
            if bot_ref[0]:
                bot_ref[0].play_pcm_into_meeting(pcm_bytes, voice_engine.sample_rate)
                logger.info("[timing] answer sent to meeting")
            if (getattr(args, "local_audio", False) or os.getenv("CRUZ_LOCAL_AUDIO") == "1"):
                voice_engine.play_pcm_local(pcm_bytes)
            else:
                dur = max(0.8, len(pcm_bytes) / (2.0 * voice_engine.sample_rate) + 0.5)
                deadline = time.time() + dur
                while time.time() < deadline and (not bot_ref[0] or bot_ref[0].is_running):
                    if stop_playback_event.is_set():
                        logger.info("[Emergency Stop] Aborting playback wait loop.")
                        break
                    time.sleep(0.05)
        finally:
            if listener_ref[0]:
                listener_ref[0].set_bot_speaking(False)

    def on_participants_update(names: List[str]):
        try:
            cruz_sheets.record_participants(args.meeting_id, names, f"Zoom Meeting {args.meeting_id}")
        except Exception as e:
            logger.error(f"Participant sync error: {e}")

    # === SOTA Semantic Endpointing & Conversational Turn-Taking Engine ===
    qa_queue = queue.Queue()
    last_bot_reply_end = [0.0]
    wake_active_until = [0.0]
    wake_speaker = [None]
    pending_preamble = [False]
    pending_text = [""]
    last_greeting_ack_epoch = [0.0]
    recent_answered_queries = deque(maxlen=25)
    last_full_question = [""]
    last_queued_query = ["", 0.0]

    last_chat_status = ["", 0.0]

    def notify_chat_status(msg: str, min_gap: float = 2.0):
        now_c = time.time()
        if msg == last_chat_status[0] and (now_c - last_chat_status[1]) < min_gap:
            return
        last_chat_status[0] = msg
        last_chat_status[1] = now_c
        if bot_ref[0]:
            bot_ref[0].send_chat_message(msg)

    def _qa_worker():
        while True:
            try:
                first_item = qa_queue.get()
                if first_item is None:
                    break
                if len(first_item) >= 4:
                    q_text, q_epoch, q_speaker, was_continuation = first_item[:4]
                else:
                    q_text, q_epoch, q_speaker = first_item[:3]
                    was_continuation = False

                now = time.time()
                # Drop stale backlog > 120s old or bot's own spoken echo
                if (now - q_epoch > 120.0) or (q_speaker in ("Cruz Scribe", "You")) or _is_bot_echo(q_text):
                    if _is_bot_echo(q_text):
                        logger.info(f"[Echo Suppressor] Discarded echoed QA query from {q_speaker}: '{q_text}'")
                    qa_queue.task_done()
                    continue

                turn_speaker = q_speaker or "Participant"
                chunks = [q_text.strip()]

                # Adaptive Turn-Taking: wait and stitch chunks while speaker is formulating query
                while True:
                    combined = " ".join(chunks).strip()
                    status, wait_time = _classify_turn(combined)

                    try:
                        next_item = qa_queue.get(timeout=wait_time)
                        if next_item is None:
                            qa_queue.task_done()
                            break
                        n_text, n_epoch, n_speaker = next_item[:3]

                        # Discard if stale or bot's own voice or acoustic echo
                        if (time.time() - n_epoch > 120.0) or (n_speaker in ("Cruz Scribe", "You")) or _is_bot_echo(n_text):
                            qa_queue.task_done()
                            continue

                        clean_n = re.sub(r"[^\w\s]", "", n_text.lower()).strip()
                        clean_comb = re.sub(r"[^\w\s]", "", combined.lower()).strip()
                        # If n_text is a longer continuation containing the partial query, upgrade chunks instead of dropping
                        if len(clean_comb) >= 6 and clean_comb in clean_n and len(clean_n) > len(clean_comb) + 6:
                            logger.info(f"[QA Stitcher] Upgraded partial query '{combined}' to fuller version ({n_speaker}): '{n_text}'")
                            chunks = [n_text.strip()]
                            qa_queue.task_done()
                            continue
                        # If n_speaker is Room Mic or duplicate acoustic bleed of running query, drop it cleanly
                        if (difflib.SequenceMatcher(None, clean_n, clean_comb).ratio() >= 0.70 and len(clean_n) <= len(clean_comb) + 4) or (len(clean_n) >= 8 and clean_n in clean_comb):
                            wh_words = {"who", "when", "where", "why", "what", "how"}
                            n_wh = set(clean_n.split()) & wh_words
                            comb_wh = set(clean_comb.split()) & wh_words
                            if n_wh - comb_wh:
                                logger.info(f"[QA Stitcher] Upgraded '{combined}' to clearer wh-question ({n_speaker}): '{n_text}'")
                                chunks = [n_text.strip()]
                                qa_queue.task_done()
                                continue
                            logger.info(f"[QA Stitcher] Dropped acoustic duplicate of running query ({n_speaker}): '{n_text}'")
                            qa_queue.task_done()
                            continue

                        # If continuation from same speaker or fallback labels, stitch into running query
                        if not n_speaker or n_speaker == turn_speaker or n_speaker in ("Participant", "Attendee", "Room Mic") or turn_speaker in ("Participant", "Attendee", "Room Mic"):
                            if n_text.strip():
                                chunks.append(n_text.strip())
                        else:
                            tokens = clean_n.split()
                            backchannel_words = {
                                "yeah", "yes", "yep", "yup", "ok", "okay", "right", "sure", "exactly",
                                "wait", "correct", "true", "cool", "fine", "hmm", "hm", "aha", "hold",
                                "second", "sec", "minute", "got", "it", "a", "haan", "ha", "han", "accha", "achha",
                                "bilkul", "theek", "thik", "sahi", "ruko", "arre", "are", "hai", "baat",
                                "listen", "sun", "suno", "dekho", "ek", "please", "bro", "bhai", "on"
                            }
                            is_backchannel = (
                                clean_n in backchannel_words or
                                all(t in backchannel_words for t in tokens) or
                                (len(tokens) <= 3 and any(t in backchannel_words for t in tokens) and not any(w in ("what", "who", "why", "how", "kya", "batao", "cruz", "scribe") for w in tokens))
                            )
                            if is_backchannel:
                                # Interjection / backchannel from someone else (e.g. "haan", "okay", "yeah exactly", "wait wait") - don't cut off main speaker
                                qa_queue.task_done()
                                continue
                            else:
                                # Genuine different speaker started a substantial sentence - process current and re-queue next
                                qa_queue.put(next_item)
                                qa_queue.task_done()
                                break

                        qa_queue.task_done()
                    except queue.Empty:
                        # Adaptive silence window elapsed
                        break

                final_query = " ".join(chunks).strip()
                qa_queue.task_done()

                # Reset wake continuation window
                wake_active_until[0] = 0.0
                wake_speaker[0] = None

                if not final_query:
                    continue

                if STOP_COMMAND_PATTERN.search(final_query):
                    logger.info(f"[Emergency Stop] Detected stop command in query from {turn_speaker}: '{final_query}'")
                    stop_playback_event.set()
                    if bot_ref[0]:
                        bot_ref[0].stop_pcm_in_meeting()
                    voice_engine.stop_local()
                    continue

                # Filter out casual fillers and chatter noise
                low_q = final_query.lower().strip()
                bare_q = low_q.strip(".,?!'\"")
                filler_words = {
                    "okay", "ok", "thank you", "thanks", "let's do it", "yes", "no",
                    "hmm", "oh", "help", "agaray", "crika", "vem", "israe", "ah",
                    "bismillah", "ata-ta", "ata ta", "good", "alright", "sure",
                    "what", "why", "wait", "fine"
                }
                if (bare_q in filler_words or len(bare_q.split()) < 2) and not _is_explicit_bot_query(final_query):
                    continue

                final_status, _ = _classify_turn(final_query)

                # Bare greeting, or a name followed by words that are not a question (e.g. "Hey Cruz", "Cruz Sonazo", "Hey Cruz Kush").
                # The bot never speaks here. It opens a short silent window only for a clean greeting.
                if final_status == "BARE_GREETING" or not _has_question_or_command_intent(final_query):
                    rest_words = re.sub(r"\b(cruz scribe|hey|hi|hello|ok|okay|ask|cruz)\b", " ", final_query.lower())
                    if re.sub(r"[^a-z]", "", rest_words) == "":
                        logger.info(f"[QA Engine] Bare greeting from {turn_speaker} ('{final_query}'). Listening for the next question for 12 seconds.")
                        wake_active_until[0] = time.time() + 12.0
                        wake_speaker[0] = turn_speaker
                        notify_chat_status("Cruz Scribe: Listening...")
                    else:
                        logger.info(f"[QA Engine] Name heard with words that are not a question, ignored (silent): '{final_query}'")
                    continue

                # Process if explicit query OR continuation from active listening with question/command intent
                if not _is_explicit_bot_query(final_query):
                    if not (was_continuation and _has_question_or_command_intent(final_query)):
                        continue

                # Guard against preambles & incomplete half-sentences (e.g. "Hey Cruz can you please", "Oh nice, can you please tell us")
                if not _has_substantive_query(final_query):
                    logger.info(f"[QA Engine] Query from {turn_speaker} is only a preamble or half-sentence ('{final_query}'). Keeping listening window open without barge-in.")
                    wake_active_until[0] = time.time() + 10.0
                    wake_speaker[0] = turn_speaker
                    # Hold the half-question so the same speaker's next words can complete it.
                    pending_preamble[0] = True
                    pending_text[0] = final_query
                    notify_chat_status("Cruz Scribe: Listening...")
                    continue

                # Check reply cooldown (only suppress utterances spoken right around/after the previous reply ended, never pre-queued questions)
                if q_epoch >= (last_bot_reply_end[0] - 0.5) and time.time() < last_bot_reply_end[0] + 1.2:
                    continue

                # Attach the previous question when a follow-up is just a short detail/elaboration request ("In detail.")
                is_detail_followup = was_continuation and len(final_query.split()) <= 4 and intelligence._is_detail_request(final_query)
                if is_detail_followup and last_full_question[0]:
                    final_query = f"{last_full_question[0]} ({final_query})"

                # Turn Deduplication Guard: Suppress acoustic echoes and repeated re-prompts within short window
                norm_q = re.sub(r"[^\w\s]", "", final_query.lower()).strip()
                for w in ("cruz", "scribe", "hey", "ok", "hello", "hi"):
                    norm_q = re.sub(r"\b" + re.escape(w) + r"\b", " ", norm_q)
                norm_q = re.sub(r"\s+", " ", norm_q).strip()

                def _query_intent_tokens(q_str: str) -> frozenset:
                    tokens = set(re.findall(r"\b(?:number|count|many|kitne|name|names|who|kaun|list|what|why|when|where|how|summary|summarize|decision|decisions|action)\b", q_str))
                    return frozenset(tokens)

                curr_intent = _query_intent_tokens(norm_q)
                now_epoch = time.time()
                is_duplicate = False
                if not is_detail_followup:
                    for prev_q, prev_ans, prev_time in list(recent_answered_queries):
                        if now_epoch - prev_time > 10.0:
                            continue
                        if curr_intent != _query_intent_tokens(prev_q):
                            continue
                        ratio = difflib.SequenceMatcher(None, norm_q, prev_q).ratio()
                        if (norm_q == prev_q) or (len(norm_q) >= 8 and (norm_q in prev_q or prev_q in norm_q)) or (ratio >= 0.85):
                            delta = now_epoch - prev_time
                            logger.info(f"[QA Deduplicator] Suppressed duplicate query from {turn_speaker} ({delta:.1f}s ago): '{final_query}'")
                            is_duplicate = True
                            break
                if is_duplicate:
                    continue

                logger.info(f"[QA Engine] Processing stitched query from {turn_speaker}: '{final_query}'")
                notify_chat_status("Cruz Scribe: Noted, checking...")
                try:
                    active_roster = list(bot_ref[0].known_participants) if (bot_ref[0] and hasattr(bot_ref[0], 'known_participants') and bot_ref[0].known_participants) else []
                    if HOST_MIC_NAME and HOST_MIC_NAME not in active_roster:
                        if any(turn.get("speaker") == HOST_MIC_NAME for turn in transcript_history if isinstance(turn, dict)):
                            active_roster.append(HOST_MIC_NAME)
                    if not active_roster:
                        active_roster = None

                    # Search the saved transcript (all lines on this PC) for words in the question.
                    qa_stopwords = {
                        "tell", "what", "discussed", "discuss", "about", "that", "this", "hey", "cruz", "askcruz",
                        "have", "with", "from", "meeting", "said", "says", "please", "explain", "detail", "detailed",
                        "last", "minutes", "minute", "discussion", "talked", "does", "did", "give", "show", "list",
                        "who", "whom", "when", "where", "which", "their", "there", "they", "them", "your", "was",
                        "were", "been", "will", "would", "could", "should", "into", "over", "under", "just", "some",
                    }
                    search_terms = [w for w in re.findall(r"[A-Za-z]{3,}", final_query) if w.lower() not in qa_stopwords]
                    # Only include roster names that are actually mentioned (or close phonetically) in the question,
                    # so unrelated participants don't flood search_context with 90+ irrelevant lines.
                    q_words_low = [w.lower() for w in search_terms]
                    for name in (active_roster or []):
                        for p in name.split():
                            pl = p.lower()
                            if len(pl) >= 3 and any(qw == pl or difflib.SequenceMatcher(None, qw, pl).ratio() >= 0.65 for qw in q_words_low):
                                if p not in search_terms:
                                    search_terms.append(p)
                    try:
                        import transcript_store as _ts
                        search_lines = _ts.search_context(search_terms, meeting_id=cruz_sheets.db_meeting_id)
                        # Time-range query support: "last N minutes", "first N minutes", "between X and Y minutes", "X se Y minute"
                        q_low_tr = final_query.lower()
                        elapsed_now = max(0.0, time.time() - getattr(cruz_sheets, "meeting_start_epoch", time.time()))
                        tr_start, tr_end = None, None
                        m_bet = re.search(r"\b(?:between|from)\s+(\d+(?:\.\d+)?)\s+(?:and|to)\s+(\d+(?:\.\d+)?)\s+min", q_low_tr) or re.search(r"\b(\d+(?:\.\d+)?)\s+se\s+(\d+(?:\.\d+)?)\s+min", q_low_tr)
                        m_last = re.search(r"\b(?:last|past|previous|pichhle|pichle)\s+(\d+(?:\.\d+)?)\s+min", q_low_tr)
                        m_first = re.search(r"\b(?:first|initial|starting|shuru\s+ke)\s+(\d+(?:\.\d+)?)\s+min", q_low_tr)
                        if m_bet:
                            tr_start, tr_end = float(m_bet.group(1)) * 60.0, float(m_bet.group(2)) * 60.0
                        elif m_last:
                            tr_end = elapsed_now
                            tr_start = max(0.0, elapsed_now - float(m_last.group(1)) * 60.0)
                        elif m_first:
                            tr_start, tr_end = 0.0, float(m_first.group(1)) * 60.0
                        if tr_start is not None and tr_end is not None and cruz_sheets.db_meeting_id is not None:
                            tr_lines = _ts.search_time_range(cruz_sheets.db_meeting_id, tr_start, tr_end)
                            for tl in tr_lines:
                                if tl not in search_lines:
                                    search_lines.append(tl)
                        # Past-meeting query support (strictly when explicitly asked, with participant/host access check)
                        if re.search(r"\b(?:last|previous|earlier|yesterday(?:'s)?|pichli|pichhli|kal\s+ki)\s+meeting\b", q_low_tr):
                            _h_aliases = {"Room Mic", "Default Microphone", "Microphone"}
                            if HOST_MIC_NAME:
                                _h_aliases.add(HOST_MIC_NAME)
                            pm_lines = _ts.search_past_meetings(
                                search_terms,
                                current_meeting_id=cruz_sheets.db_meeting_id,
                                asker_name=turn_speaker,
                                is_host=(turn_speaker in _h_aliases),
                            )
                            for pl in pm_lines:
                                if pl not in search_lines:
                                    search_lines.append(pl)
                    except Exception as e:
                        logger.warning(f"[QA Search] Transcript search failed: {e}")
                        search_lines = []
                    if search_lines:
                        logger.info(f"[QA Search] {len(search_lines)} lines from the saved transcript for '{final_query}'")

                    answer = intelligence.answer_meeting_question(
                        question=final_query,
                        speaker=turn_speaker,
                        current_participants=active_roster,
                        conversation_history=transcript_history,
                        search_lines=search_lines,
                    )

                    logger.info(f"[timing] question to answer ready: {time.time() - q_epoch:.2f}s")
                    if answer and answer.strip():
                        # Stay silent when the answer says the words were not meant for the bot (log only).
                        if re.search(r"not addressed to me|not directed at me|not meant for me", answer, re.IGNORECASE):
                            logger.info(f"[QA Engine] Not spoken (not addressed to the bot): '{answer}'")
                            continue
                        # Do not interrupt the meeting asking for clarification on ambiguous/garbled murmurs
                        low_ans = answer.lower()
                        extra_vague = ("specific topic", "referring to", "phrase mean", "in this context", "clarify what")
                        is_vague_clarification = any(cl in low_ans for cl in (
                            "could you clarify", "didn't quite catch", "wasn't a clear question",
                            *extra_vague,
                        ))
                        if is_vague_clarification and (not _is_explicit_bot_query(final_query) or any(cl in low_ans for cl in extra_vague)):
                            logger.info(f"[QA Engine] Suppressing clarification request for ambiguous query '{final_query}': '{answer}'")
                            continue

                        speak_and_broadcast(answer, source_speaker=turn_speaker)
                        record_answer_audit(turn_speaker, final_query, answer)
                        last_bot_reply_end[0] = time.time()
                        recent_answered_queries.append((norm_q, answer, time.time()))
                        last_full_question[0] = final_query
                        # Follow-up window: 10 seconds, and only the same person who asked can continue it without repeating 'Cruz'.
                        wake_active_until[0] = time.time() + 10.0
                        wake_speaker[0] = turn_speaker
                except Exception as e:
                    logger.error(f"[QA Engine] Error answering question: {e}")
            except Exception as loop_err:
                logger.error(f"[QA Engine] Critical worker loop error: {loop_err}", exc_info=True)
                time.sleep(0.1)

    qa_thread = threading.Thread(target=_qa_worker, daemon=True, name="ZoomBotQAWorker")
    qa_thread.start()

    def on_transcript(record):
        text = record.get("text", "")
        if not text:
            return
        if _is_bot_echo(text):
            logger.info(f"[Echo Suppressor] Suppressed acoustic echo of bot's own voice from {record.get('speaker')}: '{text}'")
            return

        # Local mic: label with HOST_MIC_NAME if it is set in config\.env, otherwise keep "Room Mic"
        if record.get("speaker") in ("Room Mic", "Default Microphone", "Microphone") and HOST_MIC_NAME:
            record["speaker"] = HOST_MIC_NAME
            if bot_ref[0] and hasattr(bot_ref[0], "known_participants") and HOST_MIC_NAME not in bot_ref[0].known_participants:
                bot_ref[0].known_participants.append(HOST_MIC_NAME)
                logger.info(f"Added '{HOST_MIC_NAME}' to known_participants via local microphone activity.")

        # Correct names the speech model misheard (only people who are in the meeting).
        try:
            roster_now = list(bot_ref[0].known_participants) if bot_ref[0] else []
            record["text"] = _correct_heard_names(record["text"], roster_now)
            text = record["text"]
        except Exception as e:
            logger.debug(f"Name correction skipped: {e}")

        transcript_history.append(record)

        try:
            cruz_sheets.record_segments(args.meeting_id, f"Zoom Meeting {args.meeting_id}", [{
                "speaker": record["speaker"],
                "text": record["text"],
                "start": record.get("start_sec", 0.0),
                "end": record.get("start_sec", 0.0)
            }])
        except Exception as e:
            logger.error(f"Transcript queue error: {e}")

        # Shutting down: the transcript is kept above, but the bot must not answer or speak.
        if listener_ref[0] and getattr(listener_ref[0], "stopping", False):
            logger.info(f"[Shutdown] Transcript kept, no answer: '{record.get('text', '')}'")
            return

        text = record["text"]
        onset = record.get("onset_epoch", time.time())
        spk = record["speaker"]
        now_t = time.time()

        # Explicit voice command from any meeting participant to gracefully leave the meeting
        if re.search(r"\b(?:cruz|cruz\s+scribe)\b.*\b(?:leave|exit|disconnect|end)\s+(?:the\s+)?meeting\b", text, re.IGNORECASE):
            logger.info(f"[Voice Leave] {spk} requested graceful disconnect: '{text}'")
            stop_playback_event.set()
            if bot_ref[0]:
                bot_ref[0].stop_pcm_in_meeting()
                bot_ref[0].stop()
            voice_engine.stop_local()
            return

        # Instant Emergency Stop Trigger: Interrupt immediately if stop command is detected
        if STOP_COMMAND_PATTERN.search(text):
            logger.info(f"[Emergency Stop] Interrupt triggered by {spk}: '{text}'")
            stop_playback_event.set()
            if bot_ref[0]:
                bot_ref[0].stop_pcm_in_meeting()
            voice_engine.stop_local()
            # Flush queued QA items
            while not qa_queue.empty():
                try:
                    qa_queue.get_nowait()
                    qa_queue.task_done()
                except Exception:
                    break
            wake_active_until[0] = 0.0
            wake_speaker[0] = None
            last_bot_reply_end[0] = time.time()
            if listener_ref[0]:
                listener_ref[0].set_bot_speaking(False)
            return

        is_explicit = _is_explicit_bot_query(text, onset, cooldown_until=last_bot_reply_end[0])
        # Continuation must be within wake window AND express genuine question/command intent (never ambient noise or random fragments)
        # Follow-up only from the person who asked the last question, inside the window (other people's side remarks are ignored).
        host_aliases = {"Room Mic", "Default Microphone", "Microphone"}
        if HOST_MIC_NAME:
            host_aliases.add(HOST_MIC_NAME)
        same_wake_spk = (spk == wake_speaker[0]) or (spk in host_aliases and wake_speaker[0] in host_aliases)
        cont_words = re.findall(r"[a-zA-Z]+", text.lower())
        has_cont_qword = any(w in {"what", "who", "why", "how", "when", "where", "which", "kya", "kaun", "kaise", "kab", "kahan", "kyun", "kyu", "detail", "explain", "batao", "elaborate"} for w in cont_words)
        is_audio_check_remark = any(w in {"aavaj", "awaz", "sunai", "sunaee"} for w in cont_words)
        is_peer_chatter = (
            not pending_preamble[0]
            and any(w in {"mujhe", "aap", "tum", "sir", "bhai", "yaar"} for w in cont_words)
            and not any(w in {"detail", "explain", "more", "repeat", "summarize", "summary", "participants", "names"} for w in cont_words)
        )
        is_continuation = (now_t < wake_active_until[0] and same_wake_spk
                           and _has_question_or_command_intent(text)
                           and not is_audio_check_remark
                           and not is_peer_chatter
                           and (len(cont_words) >= 3 or (len(cont_words) >= 2 and has_cont_qword))
                           and not any(bad in text.lower().split() for bad in ("idiot", "stupid", "pagal", "crazy")))
        queued_text = text
        # Completing a held half-question: stitch pending_text for the same speaker (or any speaker with >= 2 words
        # if Zoom's active-speaker indicator switched mid-question), unless it's a fresh explicit wake.
        if (not is_explicit and pending_preamble[0] and now_t < wake_active_until[0]
                and (same_wake_spk or len(text.strip().split()) >= 2) and len(text.strip().split()) >= 1):
            is_continuation = True
            queued_text = f"{pending_text[0]} {text}".strip()
            pending_preamble[0] = False
        # Traceability: record why a line was not answered, so a missed question can be checked in the log.
        if not (is_explicit or is_continuation):
            if 0.0 < wake_active_until[0] <= now_t:
                logger.info("[Wake] Listening window closed with no question.")
                wake_active_until[0] = 0.0
            if re.search(r"\bcruz", text, re.IGNORECASE):
                logger.info(f"[Wake] Name heard but not treated as a question: '{text}'")
        if is_explicit or is_continuation:
            q_low = re.sub(r"[^\w\s]", "", queued_text.lower()).strip()
            if q_low and last_queued_query[0] and (now_t - last_queued_query[1] < 3.0) and len(q_low) <= len(last_queued_query[0]) + 5 and difflib.SequenceMatcher(None, q_low, last_queued_query[0]).ratio() >= 0.85:
                logger.info(f"[QA Dedup] Skipped parallel Room Mic/Loopback duplicate: '{queued_text}'")
                return
            last_queued_query[0] = q_low
            last_queued_query[1] = now_t
            qa_queue.put((queued_text, onset, spk, is_continuation))
            # A bare greeting ("Hey Cruz") opens a short 8-second window so the question that follows
            # (often a separate speech chunk) is answered. A full question opens a 10-second window.
            if is_explicit:
                bare = _classify_turn(text)[0] == "BARE_GREETING"
                wake_active_until[0] = now_t + (12.0 if bare else 10.0)
                wake_speaker[0] = spk
                pending_preamble[0] = False
            elif is_continuation:
                # Keep the follow-up window alive while the current follow-up is being answered
                wake_active_until[0] = max(wake_active_until[0], now_t + 10.0)

    def resolve_speaker(at_epoch=None, end_epoch=None):
        if bot_ref[0]:
            if at_epoch is not None and end_epoch is not None:
                return bot_ref[0].get_speaker_for_span(at_epoch, end_epoch)
            return bot_ref[0].get_active_speaker_name(at_epoch=at_epoch)
        return None

    def get_participants():
        if bot_ref[0]:
            try:
                return [p for p in bot_ref[0].get_known_participants() if p and p.strip()]
            except Exception:
                pass
        return []
    use_browser_audio = os.getenv("BROWSER_WEBRTC_AUDIO", "true").strip().lower() in ("1", "true", "yes", "on")
    listener = DualAudioListener(
        on_transcript_callback=on_transcript,
        speaker_resolver=resolve_speaker,
        participants_provider=get_participants,
        use_browser_audio=use_browser_audio
    )
    listener_ref[0] = listener

    admitted_once = False

    def on_admitted():
        nonlocal admitted_once
        if admitted_once:
            logger.info("[AutoRejoin] Rejoined Zoom meeting — keeping existing audio listener & transcript stream.")
            return
        admitted_once = True
        logger.info("Delivering natural voice announcement...")
        speak_and_broadcast(CONSENT_ANNOUNCEMENT)
        logger.info("Starting Precision Dual Audio Listener...")
        listener.start_listening()
        if not (os.getenv("GROQ_API_KEY") or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")):
            prewarm_ollama()
        logger.info("Cruz Scribe is actively monitoring the meeting...")

    disconnect_done = threading.Event()   # set when the final sheet sync has finished (or failed)

    def on_disconnected():
        try:
            listener.stop_listening()
            # Drop questions still waiting to be answered: the bot is leaving, so do not speak them.
            while not qa_queue.empty():
                try:
                    qa_queue.get_nowait()
                    qa_queue.task_done()
                except Exception:
                    break
            listener.wait_until_stopped(timeout=20.0)   # let the last spoken sentence reach the transcript first
            cruz_sheets.flush_final()
            logger.info("Cruz Scribe disconnected cleanly.")
        except Exception as e:
            logger.error(f"Final sheet sync failed: {e}", exc_info=True)
        finally:
            try:
                sys.stdout.flush()
            except Exception:
                pass
            disconnect_done.set()

    bot = ZoomStandaloneBot(
        meeting_id=args.meeting_id,
        passcode=args.passcode,
        bot_name=args.bot_name,
        on_connect=on_admitted,
        on_disconnect=on_disconnected,
        on_participants_callback=on_participants_update,
        on_remote_audio=(listener.push_remote_pcm if use_browser_audio else None)
    )
    bot_ref[0] = bot

    def _stdin_watch():
        try:
            for line in sys.stdin:
                if line.strip().upper() in {"QUIT", "STOP", "EXIT"}:
                    logger.info("Received graceful STOP command.")
                    bot.stop()
                    break
        except Exception:
            pass

    if sys.stdin and not sys.stdin.closed:
        threading.Thread(target=_stdin_watch, name="StdinWatch", daemon=True).start()

    try:
        bot.start()
        while bot.is_running:
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        bot.stop()
        listener.stop_listening()
        while not qa_queue.empty():
            try:
                qa_queue.get_nowait()
                qa_queue.task_done()
            except Exception:
                break
        listener.wait_until_stopped(timeout=20.0)
        # Do not exit until the final sheet sync has finished (it runs on the browser thread).
        if not disconnect_done.wait(timeout=45.0):
            logger.error("Final sheet sync did not finish within 45 s; exiting anyway.")

if __name__ == "__main__":
    main()
