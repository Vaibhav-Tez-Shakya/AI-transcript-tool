# Cruz Scribe: Status Report

Date of this report: 2026-11-06
Purpose: what has been built, what works, what is blocked, and what is needed next.
Exact wording of the full conversation is in the session export (Downloads folder). This document is a summary.

---

## 1. What Cruz Scribe is

A Zoom meeting bot. It joins a meeting, hears it, transcribes it, and answers questions out loud when someone says "Cruz Scribe." It saves each meeting's transcript to a Google Sheet, one row per meeting, with one tab per day.

## 2. Decisions made

| Topic | Decision |
|---|---|
| Name | Cruz Scribe |
| Scope for v1 | Transcripts, spoken answers, recaps, time-range and advisory answers, host controls, Google Sheet |
| Monetary values | Never spoken or stored in answers (v1) |
| Who can ask | Host and co-host by default; can be widened to anyone |
| Askcruz | Path C (transcript only) for v1. Path A (service login) later |
| Consent | Announced when the bot joins. Legal team has approved the wording |
| Cost | Free build: Zoom developer app, local speech, local language model, Windows and Piper voices |
| Build order | Features first, then testing |

## 3. What is built

**Zoom bridge (C++, `bot\`)**
- Joins a meeting with the meeting number, passcode, and a short-lived token
- Authenticates with the Zoom SDK
- Receives meeting audio and plays speech into the meeting
- Reports participants, host and co-host changes, and who is speaking
- Asks for recording permission and retries until it has audio
- Stops speaking on interruption (barge-in)
- Leaves the meeting when the Python side disconnects

**Brain (Python, `src\cruz_brain.py`)**
- Transcribes meeting audio in 6-second windows, forcing no language and translating non-English speech into English
- Labels each line with the person speaking, when that can be matched
- Detects "Cruz Scribe" and the question after it
- Answers from the transcript, from past meetings the asker may access, or from a recap
- Answers host and co-host questions from the participant list
- Stores the bot's own answers in the transcript as "Cruz Scribe" lines
- Syncs the transcript to the Google Sheet about once a minute, and when the meeting ends
- Handles "how many participants," time ranges ("between 10 and 20 minutes"), advisory questions ("how is this plan"), recaps ("what did I miss"), and host "leave" and "delete transcript" with confirmation

**Answers and safety**
- Answers come only from matching transcript lines. If nothing matches, the bot says so.
- A local language model (Gemma 2B, through Ollama) writes the answer from those lines. It starts automatically if it isn't running.
- An output filter blocks money amounts, passwords, and personal details.
- Rate limits: 3 questions per person per minute, 10 per meeting.
- An audit log records questions, answers, refusals, and deletions.
- Past meetings can be used only by people who took part in them, or who the host approved.

**Search**
- Full-text index over all transcript lines. It updates automatically for each new meeting.

**Voice**
- Piper neural voice, Amy (medium), at a slightly faster pace. A sample is in `data\amy_sample.wav`.

**Google Sheet**
- One tab per day, named by the meeting's local date (for example, 2026-11-06).
- One row per meeting: Meeting ID, Title, Start, End, Participants, and the full transcript in one cell.
- Plain layout: bold header row, frozen header, wide transcript column, wrapped text, no colors.

**Health check**
- `src\health_check.py` runs every check that doesn't need a meeting. Last run: 25 passed, 0 warnings, 0 failed.

## 4. What is tested

- Offline tests: answer engine (15 of 15), new answers (6 of 6), pipeline (8 of 8).
- The full health check (25 of 25).
- Live: the bot has joined your own test meeting, heard speech, answered questions, and saved rows to the sheet. Those live runs also found and fixed several bugs.

**Not yet verified live:** response time in a full meeting, answers when several people talk at once, accuracy of the Hindi translation, and the Amy voice in the room.

## 5. What is blocked

| Item | Why | What unblocks it |
|---|---|---|
| **Joining meetings hosted by other accounts** | Zoom blocks external joins for this app (reason 63), before the host can admit the bot | Company Zoom account route, or Zoom approving the app for external meetings |
| **Raw audio for each person** | This app does not have Zoom's raw-data license, so the bot gets one mixed audio stream | Zoom granting the raw-data license |
| **Recording permission each meeting** | Zoom only allows the host or co-host to grant it | Zoom settings, if available; otherwise one click per meeting |
| **Publishing to other Zoom users** | Zoom must approve the public-client sign-in and the app | Zoom's review |

## 6. Known weaknesses

- **Speaker names in large meetings:** with many people, the bot can't reliably tell who said each line, because it only has the mixed stream. This is the raw-data license issue above.
- **Accuracy:** the speech model (base) sometimes mishears words. A GPU would allow a more accurate model at normal speed.
- **Speed:** answers are usually a few seconds after the question, but can be slower, depending on the speech model's backlog and the model server.
- **Old transcripts:** earlier meetings have approximate or blank speaker labels, because the speaker timing wasn't saved then.

## 7. Accounts and configuration (no secrets here)

- Zoom app: CruzScribe, public client sign-in (PKCE). The Beta listing ("CruzScribeBETA") uses its own settings and is not used by the bot.
- Google: signed in with the trial account. The sheet is shared only with people you name.
- Config: `config\settings.example.json` and `config\.env`. Secrets and tokens are never printed or shared in chat.
- Flags: consent on, Askcruz Path C, local model answers on, bot does not start meetings itself.

## 8. What is needed next

1. **Decide how to handle meetings hosted by others.** Choose one:
   - Company Zoom account setup (your admin), or
   - Zoom approval of the app for external meetings.
2. **Decide on the speech model.** A GPU would allow better accuracy. Tell us the graphics card, or accept the current model.
3. **Run a live test in your own meeting** (hosted from the app's account) to check response time, answers, the voice, and the sheet.
4. **Decide on the company rollout:** the company Zoom account, the company Google account, and who can use the bot.

## 9. How to run it (for a test)

1. Start your own meeting from the app's account. Keep it under 35 minutes.
2. Put its meeting number and passcode in `config\.env`.
3. Stop any old session, then start the bridge and the brain:
   ```powershell
   cd C:\Users\vaibhav\Desktop\CruzScribe
   .\bot\cruzscribe_bot.exe
   ```
   ```powershell
   cd C:\Users\vaibhav\Desktop\CruzScribe\src
   ..\.venv\Scripts\python.exe cruz_brain.py
   ```
4. Admit the bot from the waiting room, then click **Allow to record to computer**.
5. Ask one question at a time and check the brain window.
6. Press **Ctrl+C** in the brain window to leave the meeting and sync the sheet.

## 10. Open questions for the team

- Which route for meetings hosted by others: the company account, or Zoom's approval?
- Which speech model to use: the current one, or a more accurate one with a GPU?
- Who uses the bot first, and in which meetings?
- How long should transcripts be kept? (The retention period is still not set.)
