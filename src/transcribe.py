"""Speech-to-text for Cruz Scribe using faster-whisper (local, free).

Usage (from the project folder, with the virtual environment active):
    python src\\transcribe.py path\\to\\audio.wav --title "Test meeting"
"""

import argparse
import json
import wave
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel

import transcript_store

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = ROOT / "config" / "settings.example.json"
WHISPER_RATE = 16000


def load_settings():
    return json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))


def load_wav_16k(path):
    """Read a 16-bit PCM WAV file as mono float samples at 16 kHz.

    Reads WAV directly because the installed PyAV version is incompatible with faster-whisper's file decoder.
    """
    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        rate = wav.getframerate()
        frames = wav.readframes(wav.getnframes())
    if width != 2:
        raise ValueError("Only 16-bit PCM WAV files are supported for now")

    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if rate != WHISPER_RATE:
        new_len = int(len(samples) * WHISPER_RATE / rate)
        samples = np.interp(
            np.linspace(0, len(samples) - 1, new_len), np.arange(len(samples)), samples
        ).astype(np.float32)
    return samples


def transcribe_file(audio_path, model_name):
    model = WhisperModel(model_name, device="auto", compute_type="int8")
    # The hint helps the model spell the bot's name correctly, since it is the wake word.
    segments, info = model.transcribe(
        load_wav_16k(audio_path), beam_size=5, initial_prompt="Cruz Scribe"
    )
    results = [{"start": s.start, "end": s.end, "text": s.text} for s in segments]
    return results, info


def main():
    parser = argparse.ArgumentParser(description="Transcribe an audio file into the Cruz Scribe database.")
    parser.add_argument("audio", type=Path, help="path to a WAV or other audio file")
    parser.add_argument("--title", default="Test meeting", help="meeting title to store with the transcript")
    args = parser.parse_args()

    settings = load_settings()
    model_name = settings["speech_to_text"]["model"]

    print(f"Loading model '{model_name}' (first run downloads it)...")
    results, info = transcribe_file(args.audio, model_name)
    print(f"Detected language: {info.language} ({info.language_probability:.2f})")

    conn = transcript_store.connect()
    meeting_id = transcript_store.create_meeting(conn, args.title)
    transcript_store.add_segments(conn, meeting_id, results)

    print(f"Stored meeting {meeting_id} with {len(results)} segments.")
    for row in transcript_store.get_transcript(conn, meeting_id):
        print(f"[{row['start_sec']:6.2f} - {row['end_sec']:6.2f}] {row['text']}")
    conn.close()


if __name__ == "__main__":
    main()
