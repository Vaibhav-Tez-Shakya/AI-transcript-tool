# Bridge protocol: C++ Zoom component ↔ Python brain

The C++ component (`cruzscribe_bot.exe`) handles Zoom: joining, hearing, speaking.
The Python brain (`src\`) handles transcripts, answers, storage, and guardrails.

**Transport:** a local TCP connection on `127.0.0.1` (port set in `config\settings.example.json`).
**Format:** one JSON object per line (newline-delimited JSON).
**Audio:** 16-bit mono PCM at 16 kHz, sent as base64 inside the JSON. Chunks of 10 to 30 ms.

## C++ → Python (events)

| type | fields | when |
|---|---|---|
| `status` | `state` (`joining`, `waiting_room`, `in_meeting`, `failed`, `ended`), `detail` | meeting state changes |
| `participant` | `user_id`, `name`, `role` (`host`, `cohost`, `attendee`) | someone joins, leaves, or changes role |
| `audio` | `user_id`, `speaker`, `sample_rate`, `data` (base64 PCM) | meeting audio received (per participant, when available) |
| `barge_in` | none | a person speaks over the bot's answer for more than 150 ms |
| `error` | `code`, `message` | any SDK or connection error |

## Python → C++ (commands)

| type | fields | effect |
|---|---|---|
| `join` | `meeting_number`, `passcode`, `jwt` | join a meeting the user was invited to; the bot waits for host admission |
| `leave` | none | leave the current meeting |
| `speak` | `text` | synthesize speech and play it into the meeting |
| `stop_speaking` | none | stop playback and clear the queue |
| `announce` | `text` | play the consent announcement (used at join) |

## Audio messages (added with the audio step)

| direction | type | fields | meaning |
|---|---|---|---|
| C++ → Python | `audio` | `user_id` (0 = mixed), `sample_rate`, `channels`, `data` (base64 16-bit PCM) | meeting audio, mixed |
| C++ → Python | `barge_in` | none | a person talked over playback; playback was stopped |
| Python → C++ | `play_audio` | `sample_rate` (must be 32000), `data` (base64 16-bit mono PCM) | play speech into the meeting |
| Python → C++ | `stop_speaking` | none | stop playback and clear the queue |

`speak` and `announce` are not used: Python makes the speech and sends `play_audio`.
The `obf_token` in `join` is optional and needed only for meetings outside the app's own account.

## Rules
- The Python side never sends a join without a user's request.
- Passcodes and JWTs are sent only over the local connection. They are never logged.
- Monetary values never appear in `speak` text. The Python filter removes them before sending.
- Each side ignores unknown `type` values and logs them.

## Versioning
Add a `"v": 1` field to every message. Change the number when a field changes meaning.
