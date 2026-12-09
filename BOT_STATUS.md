# Cruz Scribe bot: status handoff

Use this file to continue the work in a new chat. Project folder: `C:\Users\vaibhav\Desktop\CruzScribe`.
Last full state: after the 28 Nov 2026 test logs and the offline test run on 30 Nov 2026. No live meeting has been run since the last fixes.

## 1. What the bot is

A Zoom meeting bot ("Cruz Scribe"). It joins a meeting through the browser (Playwright, Zoom web client), hears the meeting audio, writes a transcript to a local SQLite database and a Google Sheet, and answers questions out loud when someone addresses it by name ("Cruz ..." at the start of the sentence).

The C++ bot (`bot\`) is not used: it cannot join meetings hosted by other accounts. The web bot (`web_bot\`) is the only bot.

## 2. How to run

- Start: double-click `launch_gui.bat`. The GUI (`web_bot\cruz_gui.py`) asks for the Meeting ID (digits only) and the passcode (may be empty), then starts `web_bot\zoom_standalone_bot.py` as a subprocess.
- Command line (optional): `start_web_scribe.ps1 -MeetingId <id> -Passcode <code>`.
- Stop: DISCONNECT button in the GUI (sends QUIT, the bot flushes the sheet).
- The bot needs a working microphone and the computer's audio output (WASAPI loopback). The PC operator should wear headphones so the mic does not pick up speaker audio.

## 3. Files that matter

| File | Role |
|---|---|
| `web_bot\zoom_standalone_bot.py` | Zoom join, participant and active-speaker detection, consent announcement, wake-word logic, QA worker, transcript callback, name correction, audit and sheet writes. |
| `web_bot\audio_listener.py` | Mic and loopback capture, voice-activity chunking, Deepgram (primary), Groq Whisper and Gemini speech fallbacks, transcript filters. |
| `web_bot\intelligence.py` | Answer routing and prompts. AskCruz questions go to Claude with tools. Other questions go to Groq, then Gemini, then Ollama. |
| `web_bot\askcruz_client.py` | AskCruz MCP client. Read-only tool allowlist, money amounts removed from results. |
| `web_bot\tts_engine.py` | Voice: Edge TTS, with Windows SAPI fallback. |
| `web_bot\cruz_sheets.py` | Writes segments and participants to SQLite and the Google Sheet. |
| `src\transcript_store.py`, `src\sheets_sync.py`, `src\audit_log.py` | Database, Google Sheet sync, audit table. Used by the web bot. |
| `src\zoom_oauth.py`, `src\transcribe.py` | `transcribe.py` supplies `ROOT` used by `sheets_sync.py` and `zoom_oauth.py`. Do not archive it. |
| `config\.env` | All secrets and settings (see section 5). Never print or paste its values. |
| `data\cruzscribe.db` | Transcripts and audit events. |
| `data\google_tokens.bin` | Google sign-in, encrypted with Windows DPAPI (works only on this Windows account). |
| `archive\` | Old code kept for reference: `brain_route\`, `bot_stub\`, `unused\`. |

## 4. Current behaviour (as of the last change)

**Who can ask:** anyone in the meeting. No rate limit. Every answer is logged to the `audit_events` table and written to the Google Sheet as a "Cruz Scribe" line.

**Wake word:** the bot's name must be within the first 3 words of the sentence ("Cruz, ..." or "Hey Cruz, ...").
- A full question with the name opens a 10-second listening window for follow-ups from anyone.
- A bare greeting ("Hey, Cruz.") opens an 8-second window for the next question from anyone.
- A question with the name at the start but no question wording is held for up to 6 seconds. The same speaker's next words complete it (for example "Tell me about" + "Michael Patrick").
- Mentions in the middle of a sentence do not trigger an answer.
- If the model answers "not addressed to me", the bot stays silent (logged only).

**Answer routing (`intelligence.py`):**
- AskCruz questions (clients, wiki, emails, CEO, founder, tasks, contacts, "who is", "tell me about"): Claude with the AskCruz tools. Forced tool call, one tool at a time, max 300 tokens. If Claude gives nothing, the bot falls back to Groq.
- All other questions: Groq first (short system prompt, last 15 transcript lines). Then Gemini (max 600 output tokens). Then Ollama (currently not installed or not running).
- Claude's extended thinking is turned off. Planning sentences ("I should...", "The attendee...") are removed from spoken text.
- Detail requests ("elaborate", "explain", "describe", "summarize", "in detail") allow up to 4 sentences. Normal answers are one short sentence.
- Claude never answers non-AskCruz questions (user decision).

**Speech-to-text (`audio_listener.py`):**
- Deepgram Nova-3 in multi-language mode, with participant names as keyterms (up to about 28).
- Audio is cut at a pause (6 quiet chunks, about 0.4 s). Hard limit per chunk: 12 seconds.
- Deepgram timeout 3 seconds, then Groq Whisper, then Gemini STT.
- Lines of 1 or 2 words are dropped if Deepgram confidence is below 0.7 (0.4 for Devanagari text).
- Language filter: only English (Latin letters, common punctuation) and Hindi (Devanagari, romanized) are kept. Lines with other scripts are dropped, and lines with a short list of Spanish, Portuguese, Turkish and Indonesian words are dropped.
- Repeated words are dropped only when repeated 3 or more times in a row.
- Mic copies that match recent loopback (remote speaker) text within 20 seconds are dropped, unless the mic copy is clearly longer.
- Participant names heard close to a participant's first name (80%+ similar) are corrected in the transcript.

**Other:**
- Consent announcement (approved wording): "Cruz Scribe is recording and transcribing this meeting. Ask me by name if you have a question."
- The "Room Mic" label: the name in `HOST_MIC_NAME` (set per PC in `config\.env`), or "Room Mic" if empty.
- Join Audio is clicked once.
- Timing logs: `[timing] speech to transcript`, `question to answer ready`, `voice generated`, `answer sent to meeting`. Claude debug: `[Claude debug] stop_reason=... blocks=...`.

## 5. Config keys (names only, values are in config\.env)

Required: `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET`, `ZOOM_PUBLIC_CLIENT_ID`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_SHEET_ID`, `GROQ_API_KEY`, `GEMINI_API_KEY`, `DEEPGRAM_API_KEY`, `ANTHROPIC_API_KEY`, `ASKCRUZ_MCP_URL`, `ASKCRUZ_API_KEY`.

Optional (defaults in code): `HOST_MIC_NAME` (empty = "Room Mic"), `GEMINI_QA_MODEL` (gemini-3.5-flash-lite), `ANTHROPIC_MODEL` (claude-haiku-5-5), `GROQ_QA_MODEL` (qwen/qwen3.8-27b), `DEEPGRAM_MODEL` (nova-3), `DEEPGRAM_LANGUAGE` (multi), `DEEPGRAM_TIMEOUT_SEC` (3.0), `DEEPGRAM_SHORT_MIN_CONF` (0.7), `MAX_SPEECH_SECONDS` (12), `OLLAMA_MODEL` (gemma2:2b).

Removed on purpose: root `.env`, `config\jwt.txt` (expired Zoom token), `data\google_tokens.bin.expired`.

## 6. Open issues (not fixed, or fixed but not verified live)

1. **Groq daily limit (200k tokens/day)** was reached during the test. Each Groq call is now about 575 tokens (down from about 2,500), so the limit lasts about 4 times longer. A long meeting can still hit it. Decision pending: paid Groq tier, or keep the free tier and accept fallback.
2. **Ollama is not installed or running.** Its 4-second failure wait slows the fallback. Decision pending for deployment: install Ollama on each bot machine (needs a model download of about 1.6 GB, and CPU speed is slow), or remove it.
3. **AskCruz fallback:** if Claude fails on an AskCruz question, the fallback is Groq, which has no AskCruz data, so it may say "no records". Needs a decision.
4. **Speaker labels are often wrong.** Deferred by the user. The active-speaker detection reads the Zoom web page and guesses.
5. **Names:** client and participant names are still often misheard by the speech model. The chunk fix (pause-based, 12 s max) was done, but not tested live. Do NOT hardcode thousands of names (user rejected this). Options discussed: better audio (headphones), and English-only vs multi mode test.
6. **Duplicate lines:** a remote speaker's sentence can also appear as a "Room Mic" line. Decision: the PC operator wears headphones (user chose this). Software dedup is weaker.
7. **Some short Hindi replies** are still dropped by the confidence filter. Needs a check in a live log.
8. **Latency:** answers take 1 to 15 seconds, and occasionally longer when the Groq daily limit is hit.
9. **Google Sheet sign-in** can expire (invalid_grant). Fix: run `.\.venv\Scripts\python.exe src\sheets_sync.py --auth`.
10. **Gemini** works after the output-limit change (600), tested once live. Not yet checked in a meeting.
11. **One tool call at a time** for AskCruz may miss answers that need two sources.

## 7. Decisions already made by the user (do not change without asking)

- The web bot is the only bot. Use the GUI to start it.
- Anyone in the meeting can ask. No rate limit.
- AskCruz data may be spoken to the meeting (user confirmed; they have intern-level access).
- Consent wording is the approved one above.
- Claude is only for AskCruz questions.
- Non-AskCruz fallback order: Groq, then Gemini, then Ollama.
- Keep Deepgram (cloud) for speech-to-text. No local speech model for now.
- Meeting ID and passcode are typed in the GUI, not stored in code.
- The PC operator (not the meeting host) uses headphones. The deployed bot may have different hosts and operators.
- Names of team members are not hardcoded.

## 8. How the user works (follow this)

- The user wants each error discussed in plain language first (what happened, why, options with a recommendation), and then waits for a choice. Only fix after the user says so.
- If the user says "start the fixes" for a list, still confirm each fix one by one.
- Keep answers short, in simple English with some Hinglish, with clear options.
- The user will test in a live meeting and send the full log (from "Connecting" to "disconnected cleanly"). Check `[timing]`, `[Claude debug]`, `Groq`, `Gemini`, `429`, `Dropped`, `Discarded`, `Processing stitched query`, and `[Cruz Scribe]:` lines.
- Before editing any file, check that the text matches (edit tool needs exact text). Verify every change with a compile and, where possible, a live or offline test.
- The user uses this bot as a product: deployment may later be on other PCs with other operators and hosts.

## 9. Tests

- Offline test scripts were written in the scratchpad (may be cleared): `bug_sweep.py` (helpers, wake word, name correction, transcript filter, routing, TTS, config), `bug_sweep_db.py` (database and audit on a temporary database), `test_answer_chain.py` (fallback chain with fake model replies). Last run: 0 fails.
- Live checks done: AskCruz question (5.3 s, correct client list), normal question via Groq (1.4 s), Groq failure to Gemini (answered; Claude called 0 times).
- Not tested live since the last fixes: the full meeting flow, Deepgram output, the pause-based chunks, the held-question fix, the silent "not addressed" rule.

## 10. Next steps (in order)

1. User decides: Groq paid tier or not; Ollama install or remove; AskCruz fallback behaviour.
2. Run one test meeting. Send the full log. Check the points in section 8.
3. Continue with the open issues in section 6 one by one, after discussion.
