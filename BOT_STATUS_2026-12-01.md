# Cruz Scribe bot: status and next steps (1 Dec 2026)

Project folder: `C:\Users\vaibhav\Desktop\CruzScribe`
Read this first, then `BOT_STATUS.md` (older handoff, 30 Nov) for background.

## 1. Where things stand

- The 1 Dec live test log (meeting 81549111740, about 28 minutes) was reviewed. 15 errors were found and discussed one by one with the user.
- Every item from that list has a code change, except #9 (speaker labels) and #14 (answer speed).
- **None of the changes below has been tested in a live meeting.** Everything was checked only by compiling the files and, for some rules, by running small offline tests.
- The next step is a live test, then sending the full log back.

## 2. Changes made (by file)

### `web_bot/audio_listener.py`
- **Room mic setting `ROOM_MIC`** (default `on`). `off` skips the laptop mic and uses meeting audio only.
- **`MIC_DEVICE_NAME`** (optional). Opens the input device whose name contains this text. Falls back to the Windows default with a warning.
- **Startup log** names the mic actually opened: `Microphone opened at 16kHz. Device: ...`.
- **Adaptive mic pause detection.** The mic learns its background noise level. Speech must be about 2.5 times that level. Threshold is capped at 800.
- **Deepgram: two calls at once.** Each chunk goes to `language=multi` (with hints `hi` and `en`) and to `language=hi`. The multi result is used unless it returns a foreign script. Then the Hindi result is used if it is clean. If multi fails, Hindi is used. Doubles Deepgram calls per chunk (cost not yet checked against the plan).
- **Deepgram timeout** default raised from 3.0 s to 5.0 s (`DEEPGRAM_TIMEOUT_SEC`).
- **Groq fallback language** defaults to `hi` (`GROQ_STT_LANGUAGE`).
- **Room Mic echo check** now compares runs of 3 consecutive words. A mic line is dropped only if at least 80% of its 3-word runs appear in remote speech in the last 20 s.
- **Filter logs:** a drop is logged only when text is not empty. The label is now `Dropped by text filter`. Silence-hallucination drops are logged at info level.
- **Shutdown:** pending speech in the buffers is transcribed on STOP, and the STT workers drain the queue before exit (`wait_until_stopped`).

### `web_bot/zoom_standalone_bot.py`
- **Final sheet sync:** the disconnect callback logs errors (no more silent `except: pass`). The main thread waits up to 30 s for the final sync before exit.
- **Shutdown answers:** after STOP, new transcript lines are saved but not answered. Queued questions are dropped on DISCONNECT and Ctrl+C.
- **Logging:** `[Wake] Name heard but not treated as a question` and `[Wake] Listening window closed with no question.` are logged.
- **Duplicate lines removed:** `stop()` runs once; the bot no longer prints its own startup "Connecting…" line.
- **Follow-up rules:** after an answer the window is 8 s (was 15 s), and only the same person who asked can continue without saying "Cruz".
- **Name-led lines:** a line that starts with the name but is not a question gets no spoken reply and opens no window. A clean greeting ("Hey, Cruz", "Ok Cruz") opens an 8 s silent window for that person.
- **Transcript search:** before each answer, words from the question (plus participant first names) are searched in the saved database. Matching lines are passed to the answer model.

### `web_bot/intelligence.py`
- **Search lines** are added to the answer prompt (at most 25 lines).
- **Short-line filter:** transcript lines with fewer than 3 words are left out of the prompt, unless they are questions.

### `src/transcript_store.py`
- **`search_context()`:** full-text search over all saved lines on this PC, with 2 lines of context around each match.

### `web_bot/cruz_gui.py`
- **DISCONNECT** is disabled after the first press, so the shutdown line appears once.

## 3. Configuration keys (names only; values are in `config\.env`)

- `ROOM_MIC` — `on` (default) or `off`. Keep `on` on every PC: the operator's own voice comes through the mic.
- `MIC_DEVICE_NAME` — optional. Part of the mic name if a PC has several mics.
- `DEEPGRAM_TIMEOUT_SEC` — default now 5.0.
- `GROQ_STT_LANGUAGE` — default now `hi`. Set to `en` to restore English-only fallback.
- Existing keys unchanged. Do not print or paste the values of any key.

## 4. Decisions already made by the user (do not change without asking)

- Discuss each error first, then fix after the user agrees. Keep answers short and simple.
- Room mic stays on by default.
- Parallel Deepgram calls (multi and hi) approved.
- Option 3 (transcript search) approved: search the local database, not the Google Sheet.
- #14 (answer speed) accepted as it is. Do not shorten the 6-second held-question wait; the risk of splitting questions is too high.
- The wake rule (`_is_explicit_bot_query`, lead-words check) is kept as it is until the next meeting logs are checked.

## 5. Parked or open items

- **#9 Speaker labels (open, parked).** The bot still guesses speaker names from Zoom's web page, and some names are wrong.
  - Best option found: Zoom RTMS (per-participant audio with user IDs). Requires Zoom credits and a Zoom app with RTMS scopes.
  - Pricing found on Zoom's developer page: RTMS without transcripts about ₹0.93 per streaming minute; with transcripts about ₹1.86.
  - A free trial is offered through a form (not yet checked by the user).
  - Next step: check the Zoom account (credits, plan, app scopes). Do not change code until that is known.
- **Wake rule side effects (open).** Fragments such as "A Cruz" still open an 8-second window for that person and can enter the answer queue. Review after the next meeting logs.
- **Answer speed (accepted).** Typical 5–8 s; long room-mic speech can take 15–17 s. Revisit only with new log data.
- **Deepgram quota (unknown).** Parallel calls double Deepgram usage. The user has not yet checked the plan limit.
- **Groq daily token limit.** The search lines add up to 25 lines per answer, so the limit may be reached sooner.
- **Transcript search is per PC.** Each PC answers only from its own `data\cruzscribe.db`. A new user starts with an empty database.
- **Google token.** `data\google_tokens.bin` works only on the original Windows account. Other users must sign in themselves to use the sheet.

## 6. What to check in the next meeting log

1. `Microphone opened at 16kHz. Device: ...` — which mic was opened.
2. `Room mic is OFF` should not appear (ROOM_MIC is on).
3. `[STT Deepgram ... hi-mode ...]` — lines recovered by the Hindi call. Count them.
4. `[STT Dispatcher] Deepgram note: ... timed out` — count timeouts. If many, the two parallel calls may be the cause.
5. `Dropped by text filter` — check what is still lost. Silent chunks should no longer appear.
6. `[QA Search] N lines` — the search found matches for the question.
7. `[Wake] Name heard but not treated as a question` and `Listening window closed` — check for false windows.
8. Room Mic lines — check for real room speech missing, and for duplicates.
9. `Disconnecting…` appears once.
10. `Cruz Scribe disconnected cleanly` and `All final transcripts successfully synced` both appear. If `Final sheet sync failed` appears, the sheet is missing the last lines.
11. Check the Google Sheet for the last sentences spoken before DISCONNECT.
12. Note any answer that was wrong, spoken when it should not have been, or missing.

## 7. Instructions for the next agent (Antigravity)

1. **Read this file, then `BOT_STATUS.md`.** Do not change code until the user confirms the next step.
2. **Ask before fixing.** The user wants each error discussed in plain language first (what happened, why, options with a recommendation), then a decision, then the fix.
3. **Verify every change** by compiling the changed file (`.venv\Scripts\python.exe -m py_compile <file>`). Test small rules offline where possible.
4. **Do not print secrets.** Never show values from `config\.env`.
5. **Do not edit `config\.env`** unless the user asks. Tell the user which key to add instead.
6. **Use the user's words in Hinglish and simple English.** Keep answers short, with clear options.
7. **Research requests:** ask for the rigor level first (5 ft Quick, 10 ft Verified, 50 ft Deep, or 100 ft Staged). Cite sources for every claim.
8. **Next live-meeting log:** when the user sends it, go through section 6 above, list any new errors, and discuss them one at a time.
9. **Open decision for the user:** whether to pursue Zoom RTMS for speaker names (#9), after the Zoom account check.
10. **Do not change the wake rule** until the user has reviewed the next meeting logs.
