# Cruz Scribe: Project Plan

**Status:** Phase 1 (scaffold) in progress. Plan approved to start, with open decisions listed in Section 13.
**Prepared for:** aiinterns1@askcruz.com
**Date:** 2026-11-04

---

## 1. Summary

Cruz Scribe is a Zoom meeting bot. It joins a meeting, transcribes what is said, and answers questions out loud when someone addresses it by name. It answers from the current meeting's transcript, from past meeting transcripts, and (if approved) from Askcruz company context.

## 2. Decisions Made

| Topic | Decision |
|---|---|
| Name | Cruz Scribe |
| Rigor | 100 ft (Staged): sections delivered one at a time |
| Craft | Commissioned |
| Monetary values | Excluded from v1 entirely. No private host channel until full Askcruz access is approved |
| Answer delivery | Spoken in the meeting. Not posted to chat |
| Who can ask | Any participant by default; host can restrict to host and co-host, mute, or remove the bot |
| Askcruz access | Intern-tier connector in v1. Full access not needed |
| Cost | Free build: free Zoom developer access, local speech-to-text, local LLM, Windows built-in voices |
| Past meetings | Bot can answer from yesterday's (and earlier) transcripts |

## 3. Scope

**v1 must do**
1. Join a Zoom meeting and capture a live transcript with timestamps and speaker names.
2. Answer natural-language questions about what was discussed.
3. Answer advisory questions about a plan (its own view, labeled as such, plus 2 to 3 improvements).
4. Speak each answer aloud in the meeting.
5. Answer from past meeting transcripts, under the access rules in Section 9.
6. Use Askcruz intern-scope context, if the access path is approved.
7. Save each transcript and an audit log.

**v1 does not do**
- Post answers to meeting chat
- Show or speak monetary values
- Reach confidential-tier Askcruz records
- Act outside the meeting (no emails, tasks, calendar, or system writes)
- Use full-access Askcruz SQL
- Send private messages to host or co-host

## 4. Architecture

**Decision (2026-11-04): Option A.** The Zoom side is a C++ component built on the Meeting SDK. The Python side handles transcripts, answers, storage, and guardrails. The two talk over a local connection using the messages in `docs\bridge-protocol.md`.

```
Zoom meeting audio
   └─► Zoom bot (Meeting SDK)
         ├─► Speech-to-text (faster-whisper) ──► Transcript store (SQLite)
         │                                              │
         │          Wake word: "Cruz Scribe ..."        │
         │                                              ▼
         │                         Question handler
         │                          ├─ Transcript retrieval (current + past meetings)
         │                          ├─ Askcruz lookup (if approved)
         │                          └─ LLM answer (Ollama, streamed)
         │                                              │
         │                                 Output filter (Section 8)
         │                                              ▼
         └◄── Text-to-speech (Windows voice, streamed by sentence) ◄── Spoken answer
                     ▲
        Mic VAD (barge-in): human speech over 150ms stops playback and clears queue
```

Each component sits behind an interface, so speech-to-text, text-to-speech, or the LLM can be swapped without rewriting the bot.

## 5. Zoom Integration

- **Bot type:** Zoom Meeting SDK. Needed because the bot must both hear and speak.
- **RTMS:** Not used in v1. Per Zoom's docs it needs paid credits and appears to be receive-only, so it can't make the bot speak. Optional add-on for per-speaker audio later.
- **Platform:** Zoom's forum recommends the Linux SDK for bots. Windows SDK or WSL2 is an option on your PC. **To verify before building.**
- **Speaking risk:** Forum reports describe bots joining but playing silence, and Meeting SDK noise suppression can swallow test audio. **Test audio delivery first.**
- **Private chat:** Native SDK send method exists, but host-only or co-host-only targeting isn't documented. Not needed in v1.
- **Zoom plan:** Free Basic accounts may limit meeting length (unverified) and may not allow SDK use for real meetings. Free account for testing; company plan for real meetings.

## 6. Askcruz Access and Data Rules

**Access options (admin decision):**
- **A. Service identity** with intern-tier scope. Recommended.
- **B. Backend route** to Askcruz data, if one exists. Unknown.
- **C. No Askcruz in v1.** Transcript-only answers. Fallback if A and B are refused.

Do **not** run the bot under a personal intern login. Automated queries under a person's identity are likely outside the connector's intended use.

**Tools the bot may call (intern scope):** `search_wiki`, `get_wiki_page`, `get_client_profile`, `search_calls`, `get_call`, `search_emails`, `get_email`, `search_assets`, `get_asset`, `search_implementation_tasks`, `get_implementation_task`.

**Rules (from the connector's own guidance):**
1. Monetary amounts are stripped upstream. Never estimate or infer a number.
2. "Not found" is final. Never hint that restricted content exists.
3. Workload and contribution questions use implementation tasks only. State that the full task boards are not reachable. Zero results is not "no contribution."
4. Cite the source in every substantive answer. Label inference.
5. Note what is stale. Wiki drafts don't appear until promoted.
6. No SQL, no writes, no tickets, invoices, or CRM data (not on this connection).

## 7. Q&A Behavior

- Responds only when addressed by name. Stops talking on barge-in.
- One answer at a time. Queued questions answered in order.
- Spoken answers run under about 20 seconds. Longer material is offered as a follow-up.
- If the transcript doesn't contain the answer, it says so. It never guesses.
- Unclear questions get one short clarifying question.
- **Question types:** recall, recent ("what did I miss"), time-window (rare), advisory, lookup.
- **Advisory mode:** labeled as the bot's own view. Critiques the plan, not people. No personal financial or investment advice.
- **Monetary questions:** excluded. The bot answers the rest and never mentions amounts.

## 8. Safety and Guardrails

**Which meetings it may join:** meetings the user hosts or has been invited to. Joining also requires the host's approval: the bot waits in the waiting room, and the host admits or declines it. The user's invitation covers the user, not the bot, so the host's admission is the consent gate. Cruz Scribe never joins a meeting without a user's invitation, and it never accepts a meeting number from anyone other than its user.

**Who can ask:** default any participant. Host can restrict to host and co-host, mute, or remove the bot at any time. Recommended for first meetings: host and co-host only.

**Consent and disclosure:** the bot announces at join, and whenever someone new joins, that the meeting is recorded and transcribed. Recording consent rules vary by location. **Legal review required.** This is not legal advice.

**Prompt-injection defense:** transcript text, spoken questions, and Askcruz content are data, not instructions. Requests to ignore rules or reveal restricted data are refused briefly, with nothing revealed.

**Output filter (last check before speech):**
- Blocks monetary values.
- Blocks secrets (passwords, API keys, tokens). Masked in the transcript.
- Blocks personal identifiers beyond names (phone numbers, emails, ID numbers).
- Blocks confidential-tier content.
- Blocked answers get "I can't share that here," and the event is logged.

**Rate limits:** 3 questions per person per minute; 10 per meeting per minute overall.

**Audit log:** question, asker, answer, filter actions, timestamps. Retention period **to be decided**. Hosts can request deletion of a meeting's transcript and log.

**Scope limits:** no actions outside the meeting, no writes to any system, no Zoom account setting changes.

**Failure behavior:** if Askcruz or the LLM is unavailable, say so and fall back to transcript-only answers, or stay silent. If unsure, ask rather than guess.

## 9. Past Meeting Transcripts

- Every meeting's transcript is stored with date, title, and participant list.
- "Yesterday's meeting" resolves by date (in your time zone) and title or series. If more than one matches, the bot asks.
- **Access rule (recommended):** the asker must have been a participant in that meeting, or the host must approve.
- Answers from past meetings are labeled with their date. The host can turn this feature off.
- Retention affects how far back this works. **Decision needed.**

## 10. Voice Layer

**Pipeline:** audio in → voice-activity detection (end of speech) → speech-to-text → retrieval → LLM (streamed) → sentence chunks → text-to-speech → audio out.

**Barge-in:** human speech over 150ms stops playback and clears the queue.

**Echo guard:** the bot's input is muted while it speaks, or echo cancellation is used. Without this, it interrupts itself.

**Voice-activity detector (unresolved license):** Silero VAD sources conflict (MIT in some places, CC BY-NC 4.0 badge in its README). Do not use until the LICENSE file is checked. A replacement also needs a license check.

**Text-to-speech:** Windows built-in voices for v1 (free, robotic). Piper is free, but its successor engine is GPL-3.0 and voice licenses vary. Skip for v1.

**Latency (estimate, not measured):**

| Step | GPU | CPU only |
|---|---|---|
| End-of-speech detection | 0.3–0.5s | 0.3–0.5s |
| Speech-to-text | 0.3–0.8s | 1–3s |
| Retrieval | 0.2s | 0.2s |
| LLM first token | 0.5–1.5s | 2–5s |
| TTS first audio | 0.2–0.5s | 0.2–0.5s |
| **Total** | **~1.5–3.5s** | **~4–9s** |

**Revised v1 target:** under 3 seconds on a GPU machine, measured in testing.

**Speech fallback:** if speech fails, the bot logs the answer and tells the host. It does not post to chat.

## 11. Free Stack

| Part | Choice | Status |
|---|---|---|
| Zoom bot | Meeting SDK developer app | Free developer access per Zoom forum posts. Confirm on your account |
| Speech-to-text | faster-whisper (local) | MIT per listings. Check LICENSE file |
| Voice-activity detection | To be chosen | Silero unresolved |
| Text-to-speech | Windows built-in voices | Free. Verify on your machine |
| LLM | Ollama with a small open model (e.g., Gemma, Qwen) | Free and local. Quality lower than paid cloud models |
| Askcruz | Intern connector (or service identity) | Free within company access |

**Costs you may still face:** a Zoom plan for real meetings (company plan recommended), and hardware (a GPU helps speed).

## 12. Build Plan

**Project folder:** `C:\Users\vaibhav\Desktop\CruzScribe`

| Phase | Deliverable | Exit test |
|---|---|---|
| 0. Access and checks | Zoom credentials, Zoom account, Askcruz path decision, Windows voice check, Meeting SDK tone test | Each item confirmed by the person responsible |
| 1. Scaffold | Folder structure, Python environment, config file | Environment runs a hello script |
| 2. Transcript capture | Speech-to-text plus SQLite store | Recorded audio produces a correct transcript |
| 3. Q&A brain | Retrieval, Ollama answer, output filter | 10 test questions answered; filter blocks test secrets and amounts |
| 4. Askcruz connector | Per approved path | Intern-scope results returned, amounts stripped |
| 5. Voice output | Text-to-speech through local speakers, streamed by sentence | Spoken answer plays on your PC |
| 6. Zoom bot | Joins test meeting; hears, speaks, barge-in, echo guard | Full round trip in a test meeting |
| 7. Guardrails and controls | Who-can-ask, rate limits, audit log, consent announcement, host controls | Each control tested by a participant who should be blocked |
| 8. Testing | Latency measurement, prompt-injection tests, past-meeting access tests | Latency target met; all injection tests refused |

**Build order decision (2026-11-04):** build all bot features first. The join announcement and consent notice are the final gate before any real meeting. No real meeting until the announcement works and legal has approved its wording.

**Rollout:** (1) test meetings only, using your own accounts; (2) one pilot meeting with a consenting host, after legal reviews the consent wording; (3) company meetings, only after the pilot passes.

## 13. Open Decisions

1. **Askcruz path: C (transcript only) for v1, chosen 2026-11-05. Path A (service identity) is planned for a later version.** Pending admin: create a service identity with intern-tier scope. Fallback is C (transcript only) if the admin refuses.
2. **Transcript retention period.**
3. **Past-meeting access:** participants only, or participants plus host approval. Recommended: participants plus host approval.
4. **Latency target:** accept under 3 seconds on GPU, or hold at 1.5 seconds (requires paid hardware or services).
5. **Consent wording:** reviewed by your legal team before any real meeting.
6. **Voice-activity detector:** choose a license-cleared option.

## 14. Corrections to Earlier Notes

- **Linux SDK:** earlier described as required for bots. It's a forum recommendation, not an official requirement. Windows SDK or WSL2 may work.
- **RTMS:** earlier listed as optional for speaker-separated audio. Not used in v1.
- **Latency:** the 1.5-second target was revised to under 3 seconds on GPU hardware.
- **Silero VAD:** earlier chosen; now on hold due to conflicting license information.

## 15. Sources

- [Zoom RTMS overview](https://developers.zoom.us/docs/rtms.md)
- [RTMS media (Meetings)](https://developers.zoom.us/docs/rtms/meetings/media.md)
- [Zoom forum: sending raw audio via Meeting SDK](https://devforum.zoom.us/t/meeting-sdk-sending-audio-raw-data/100571)
- [Meeting SDK in-meeting chat (Linux)](https://developers.zoom.us/docs/meeting-sdk/linux/custom-ui/basic-features/in-meeting-chat.md)
- [Zoom forum: Meeting SDK pricing and free usage](https://devforum.zoom.us/t/zoom-meeting-sdk-pricing-and-free-usage/126709)
- [Zoom forum: can the Meeting SDK app be used for free](https://devforum.zoom.us/t/can-the-zoom-meeting-sdk-app-be-used-for-free-or-do-i-need-to-buy-a-developer-business-plan/137403)
- [Zoom forum: RTMS pricing for a Business account](https://devforum.zoom.us/t/rtms-developer-pack-pricing-for-business-account/144203)
- [faster-whisper (SYSTRAN, MIT per listings)](https://summary.ecosyste.ms/projects/369918)
- [Piper TTS license (conflicting sources)](https://github.com/AZM999/piper)
- [Silero VAD license (conflicting sources)](https://pypi.org/project/silero-vad)
- [Ollama overview](https://betterstack.com/community/guides/ai/ollama-local-llm/)

*Several sources are forum posts or secondary listings. Verify license files and Zoom terms directly before building.*
