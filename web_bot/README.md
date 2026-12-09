# Cruz Scribe — Web Bot (`web_bot/`)

Autonomous Playwright Zoom Web Client AI Meeting Assistant that joins Zoom calls via browser WebRTC, captures dual-stream WASAPI audio (local mic + remote loopback), transcribes live speech, answers spoken wake-word questions in a neural voice inside the meeting, and syncs participants and transcripts to SQLite (WAL) and Google Sheets.

---

## Architecture (`web_bot/` & `src/`)

- **`web_bot/cruz_gui.py`**: Tkinter desktop launcher with Meeting ID / Passcode inputs, `--local-audio` option, `FOR_DISABLE_CONSOLE_CTRL_HANDLER="1"`, and graceful `QUIT\n` shutdown.
- **`web_bot/zoom_standalone_bot.py`**: Automates Zoom Web Client (`https://app.zoom.us/wc/join/...`), injects the `44100 Hz` WebAudio virtual-microphone mixer (`playPcmIntoZoom` with `GainNode = 0.72` headroom), unmutes Zoom audio, tracks participants (`_scan_participants`) and active speakers (`_poll_active_speaker_browser`), filters wake-word queries (`_is_explicit_bot_query`), and broadcasts spoken TTS responses.
- **`web_bot/audio_listener.py`**: Captures `16 kHz` local microphone + Windows WASAPI loopback audio, skips local echoes pre-STT (`_in_mic_window`) and post-STT (`_is_loopback_echo`), resolves speakers via midpoint lookup (`_resolve_mid_speaker`), filters Whisper hallucinations (`_clean_transcript_text`), and runs a 4-worker (`STT_WORKERS = 4`) 3-tier STT cascade:
  1. **Groq** `whisper-large-v3` (`audio.translations.create`, primary)
  2. **Gemini** `gemini-3.5-flash-lite` (AFC disabled, burst/cooldown failover with `300s` `429` / `15s` `503` cooldowns)
  3. **Local `faster-whisper`** (`base`, `int8` CPU, serialized with `_whisper_infer_lock`, offline fallback)
- **`web_bot/intelligence.py`**: Q&A engine prioritizing **Groq `qwen/qwen3.8-27b`** (`max_tokens=300`, `<think>` stripping) -> **`gemini-3.5-flash-lite`** (AFC disabled) -> **local Ollama `gemma2:2b`** (offline fallback only).
- **`web_bot/tts_engine.py`**: Synthesizes `44100 Hz` 16-bit mono PCM via `edge-tts` (`en-US-JennyNeural`, `rate="+0%"`, `pitch="-2Hz"`) in an isolated OS thread, applying warm high-frequency smoothing (`[0.15, 0.70, 0.15]`), 20ms fade-in/out, and RMS/soft-knee peak leveling (`tanh` cap).
- **`web_bot/cruz_sheets.py` & `src/sheets_sync.py` / `src/transcript_store.py`**: Thread-safe SQLite WAL persistence (`_wake_event` + `db_lock` queue drain) and OAuth Google Sheets synchronization (`20s` retry backoff on sync errors).
- **`tests/test_10min_video.py`**: Automated 10-minute normal + stress regression harness against MKV video audio (`Adarsh Baal Vidyalaya`).

---

## Abhi Tak Kya Kiya Hai (Completed Work & Verified Results)

### 1. Voice Quality & Zoom Audio Injection (Fix #1)
- Switched from fast/robotic `en-US-AriaNeural` (`rate="+8%"`) to **`en-US-JennyNeural`** (`rate="+0%"`, `pitch="-2Hz"`), acoustic smoothing, 20ms fades, and RMS/peak leveling.
- Added a **`GainNode` (`0.72`)** in `playPcmIntoZoom` (`44100 Hz` WebRTC mixer) without breaking Zoom WebRTC track consumption (`liveDests: 1`, `consumed >= 3`, `micErrorBanner: False`).
- **Live feedback (`19:54–21:21`)**: Attendees confirmed natural voice quality (`"the voice is fine"`, `"only voice is good"`).

### 2. Latency Optimization — Option A (Fix #2)
- Switched Q&A primary from local Ollama (`27.05s` timeouts on 8.4 GB RAM) to **Groq `qwen/qwen3.8-27b`**, and skipped Ollama prewarm at Zoom join when cloud keys exist.
  - **Live Q&A latency**: **`0.22s – 0.48s`** consistently across `19:54–21:21`.
- Fixed the `_queue_transcription` echo-skip bypass (removed `not locked_speaker` blocker), tightened `_in_mic_window` (`+0.55s` tail), tuned `MAX_SILENCE_CHUNKS` (`20 -> 10`) and `MAX_SPEECH_SECONDS` (`14.0 -> 6.0`), set `STT_WORKERS = 4`, and reordered STT to **Groq `whisper-large-v3`** (smart `1.1s` pacing) -> **Gemini** (AFC disabled) -> **`faster-whisper`** (`_whisper_infer_lock`).
  - **STT performance**: `p50 = 0.30s` (`max = 0.41s`) in 10m tests and `~1.5s–2.5s` end-to-end in live calls with zero `429` limits across 55+ minutes.

### 3. Speaker Attribution, Roster Hygiene & Avatar Initials (Fix #3 + Live Fix)
- Filtered `"Joining..."`, `"Connecting..."`, UI controls, and 2-letter ALL-CAPS avatar initials (`"PS"`, `"YS"`, `"JA"`) in `_scan_participants` and `_poll_active_speaker_browser` so Zoom audio-off tiles stop falling back to `Attendee:`.
- Prioritized exact Participants-panel talking-mic rows (`mic--speaking`) and smallest single-name video tiles, tightened timeline lookup (`best_diff = 1.5s`, sticky expiry `2.0s`), added midpoint speaker lookup (`_resolve_mid_speaker`), and unified local mic display name with the Zoom roster (`Vaibhav Shakya`).

### 4. Wake Words & Whisper Hallucination Filters (Fix #4 & #5)
- Fixed `?` punctuation stripping in `_is_explicit_bot_query` (e.g. `"Hey Cruz?"`), added STT variants (`cruisecribe`, `crewscribe`, `cruzscribe`, `krooz`, `scrybe`, etc.), raised SNR floor (`0.55 * SILENCE_THRESHOLD_RMS`), and filtered YouTube/diarization hallucinations (`SPEAKER 2`, `subscribe to our channel`, `Thanks for watching.`).

### 5. Google Sheets Race Fix & OAuth Re-Auth
- Fixed `cruz_sheets.py` `_process_queue` vs `flush_final()` race condition via `_wake_event` so `sync_queue` is only drained inside `db_lock`.
- Added `20s` error retry backoff in `cruz_sheets.py`, refreshed expired Google OAuth tokens (`data/google_tokens.bin`), and verified clean live disconnect sync (`All final transcripts successfully synced to Google Sheet.`).

### 6. Automated 10-Minute Normal & Stress Test (`tests/test_10min_video.py`, Episode 2 `0:00–10:00`)
All **8/8** checks passed (`EXIT_CODE=0`):
- **Normal 10m VAD Scan**: `151` voiced chunks across `600s` (`9,375` frames)
- **Normal 10m Live STT**: `10/12` clips (`p50 = 0.30s`)
- **Normal Q&A + TTS + WebRTC + WAL**: Q&A `p50 = 0.22s`, TTS `1.45s`, `10` DB rows, `4` participants
- **Stress 300-Clip Echo/Noise Gate**: `0/300` leaked
- **Stress 4-Worker Burst + Failover**: `9/10` in `21.13s`, offline `faster-whisper` fallback `5.76s`
- **Stress 10x DOM/Speaker Flap**: `10/10` exact swaps
- **Stress 5x Q&A Flood + Guard**: `avg = 0.28s`, `max = 0.45s`
- **Stress 500-Row WAL + Flush**: `500/500` persisted in `0.13s`

---

## Aage Kya Karna Hai (Pending Fixes & Next Steps)

Observed in the `19:54–21:21` live Zoom sessions and Google Sheet API inspection (`2026-11-10` vs `2026-11-12`):

1. **One-Shot `"Hey Cruz"` Response Reliability (Pending)**
   - **Problem**: Saying `"Hey Cruz"` followed by a brief pause makes Cruz reply immediately (*"Hello, I am here and listening"*), engaging `set_bot_speaking(True)` over the user's real question. Also `MAX_SILENCE_CHUNKS = 10` (`0.64s`) splits multi-clause questions across chunks, bare `"scribe"`/`"cruise"` falsely triggered on mid-sentence talk (`"school scribe"`, `"will say cruise"`), and `Opened Zoom Participants panel` kept re-toggling roughly every 15s.
   - **Next Fix**:
     - Add a **smart `3.5s` follow-up hold** when a callout is just a bare greeting (`<= 3` words with no question yet) to merge the real question cleanly instead of interrupting.
     - Increase `MAX_SILENCE_CHUNKS` (`10 -> 14–15`, `~0.9s–0.96s`) so multi-clause questions stay together, shorten post-reply lock (`1.5s -> 0.5s`), require greeting/question context for bare `"scribe"`/`"cruise"`, and fix `panel_open` so Participants stops re-toggling.

2. **Improve Hinglish & Wake-Word STT Clarity (Pending)**
   - **Problem**: Groq `audio.translations.create` runs without a domain `prompt` or `temperature=0.0`, causing `"Cruz Scribe"` to turn into `"Kruzkreil"` / `"KlugeKreim"` / `"cruise crime"` and short Hinglish clips to drift into foreign-language guesses (`"Kamu raci ya pipas"`, `"Shabbos"`, `"Thank you, Willow"`).
   - **Next Fix**:
     - Run `_bench_stt.py` (with `config/.env` loaded) comparing prompted `whisper-large-v3` `translations` vs `whisper-large-v3-turbo` (`language="en"`) vs `gemini-3.5-flash-lite` on Hindi/Hinglish clips.
     - Pass a dynamic **`prompt`** (`"Cruz Scribe"` + live participants) and `temperature=0.0` to eliminate name misspellings and gibberish.

3. **Match Google Sheet Formatting to `2026-11-10` Screenshot (Pending)**
   - **Observed Diff**:
     - Target `2026-11-10` tab: `frozenRowCount = 1`, `colWidths = [130, 130, 130, 130, 130, 130]`, `rowHeights = 21px`, `verticalAlignment = 'MIDDLE'`, `wrapStrategy = 'CLIP'`, bold Row 1 header, compact single-line rows.
     - Current `2026-11-12` (`src/sheets_sync.py`): `WRAP`, `TOP`, wide variable columns `[90, 220, 110, 130, 220, 700]`, plus `autoResizeDimensions`.
   - **Next Fix**: Update `format_day_tab` in `src/sheets_sync.py` so all new tabs/rows use exact `2026-11-10` formatting (`CLIP`, `MIDDLE`, `130px` columns `A–F`, `21px` rows, bold header row + normal data rows) and re-format `2026-11-12`.

4. **Post-Verification Cleanup (Pending)**
   - Remove temporary `.bak*` backup files in `web_bot/` and `data/google_tokens.bin.expired` once all live fixes are signed off.

---

## Quick Run Commands

    # Launch Cruz Scribe Desktop GUI
    .\.venv\Scripts\python.exe web_bot\cruz_gui.py

    # Run 10-minute Normal + Stress Regression Suite (Episode 2)
    .\.venv\Scripts\python.exe tests\test_10min_video.py 1

    # Manually Sync / Re-auth Google Sheets
    .\.venv\Scripts\python.exe src\sheets_sync.py
