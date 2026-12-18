"""
Cruz Scribe - High-Definition Neural Voice Engine
Uses edge-tts (in an isolated OS thread to prevent asyncio loop conflicts) + PyAV (av)
to synthesize native 44.1kHz 16-bit mono PCM matching Chromium WebAudio cleanly.
"""

import os
import io
import re
import av
import json
import asyncio
import logging
import threading
import urllib.request
import urllib.error
import numpy as np
try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None
import edge_tts

logger = logging.getLogger("CruzVoice")


def clean_speech_text(text: str) -> str:
    """Pre-processes text for high-naturalness conversational speech synthesis.
    Strips raw markdown formatting, bullet symbols, hashtags, brackets,
    tool call / XML tags, JSON blobs, and formats acronyms/punctuation for fluid human-like speech delivery."""
    if not text or not text.strip():
        return ""
    # Strip tool calling XML or reasoning blocks (e.g. <tool_call>...</tool_call>, <think>...</think>)
    t = re.sub(r'<tool_call>[\s\S]*?</tool_call>', '', text, flags=re.IGNORECASE)
    t = re.sub(r'<tool_response>[\s\S]*?</tool_response>', '', t, flags=re.IGNORECASE)
    t = re.sub(r'<think>[\s\S]*?</think>', '', t, flags=re.IGNORECASE)
    t = re.sub(r'<(?:tool_call|tool_response|think)>[\s\S]*$', '', t, flags=re.IGNORECASE)
    # Strip any remaining XML/HTML tags
    t = re.sub(r'<[^>]+>', '', t)
    # Strip raw JSON structures if leaked { ... }
    t = re.sub(r'\{[\s\S]*?\}', '', t)
    # Remove markdown link markup [Text](url) -> Text
    t = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', t)
    # Remove markdown bold/italics
    t = re.sub(r'(\*\*|\*|__|_)', '', t)
    # Remove markdown headers (#, ##, etc.)
    t = re.sub(r'^#{1,6}\s*', '', t, flags=re.MULTILINE)
    # Remove markdown list bullets (- item, * item, 1. item)
    t = re.sub(r'^\s*[-*•]\s+', '', t, flags=re.MULTILINE)
    t = re.sub(r'^\s*\d+\.\s+', '', t, flags=re.MULTILINE)
    # Remove code blocks and inline backticks
    t = re.sub(r'```[\s\S]*?```', '', t)
    t = re.sub(r'`([^`]+)`', r'\1', t)
    # Expand common symbols for natural conversational pronunciation
    t = t.replace('&', ' and ')
    t = t.replace('%', ' percent ')
    t = t.replace('@', ' at ')
    t = t.replace('w/', 'with ')
    # Normalize excessive dashes or colons into gentle pauses
    t = re.sub(r'\s*--\s*', ', ', t)
    t = re.sub(r'\s+-\s+', ', ', t)
    t = re.sub(r':\s*', ', ', t)
    # Normalize whitespaces
    t = re.sub(r'\s+', ' ', t).strip()
    return t


class VoiceEngine:
    def __init__(self, voice: str = "en-IN-NeerjaExpressiveNeural", rate: str = "+0%", sample_rate: int = 44100, pitch: str = "+0Hz"):
        self.voice = voice
        self.rate = rate
        self.pitch = pitch
        self.sample_rate = int(sample_rate)
        self._play_lock = threading.Lock()
        self._cartesia_voice_id = os.getenv("CARTESIA_VOICE_ID", "").strip()
        engine_label = "Cartesia Sonic + Edge-TTS fallback" if os.getenv("CARTESIA_API_KEY", "").strip() else self.voice
        logger.info(f"High-Definition Neural Voice Initialized ({engine_label}, speed={self.rate}, pitch={self.pitch}, {self.sample_rate}Hz).")

    def _finalize_pcm(self, raw_pcm: bytes) -> bytes:
        """Applies 5ms boundary fade and gentle peak normalization to 16-bit mono PCM."""
        if not raw_pcm:
            return b""
        pcm_arr = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32)
        fade = min(220, len(pcm_arr) // 10)
        if fade > 0:
            pcm_arr[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
            pcm_arr[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
        peak = float(np.max(np.abs(pcm_arr))) if pcm_arr.size else 0.0
        if peak > 1000.0:
            pcm_arr = pcm_arr * (24000.0 / peak)
        return np.clip(pcm_arr, -32767, 32767).astype(np.int16).tobytes()

    def _resolve_cartesia_voice_id(self, api_key: str) -> str:
        """Returns CARTESIA_VOICE_ID from env or auto-selects an Indian/English voice from Cartesia."""
        env_vid = os.getenv("CARTESIA_VOICE_ID", "").strip()
        if env_vid:
            self._cartesia_voice_id = env_vid
            return env_vid
        if self._cartesia_voice_id:
            return self._cartesia_voice_id
        try:
            req = urllib.request.Request(
                "https://api.cartesia.ai/voices",
                headers={
                    "X-API-Key": api_key,
                    "Cartesia-Version": "2025-04-16",
                },
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                voices = json.loads(resp.read().decode("utf-8"))
            if isinstance(voices, dict):
                voices = voices.get("data", [])
            # Prefer an Indian English voice if available, otherwise any English voice
            for v in voices or []:
                name_desc = f"{v.get('name', '')} {v.get('description', '')}".lower()
                if "indian" in name_desc or "india" in name_desc:
                    self._cartesia_voice_id = v.get("id", "")
                    if self._cartesia_voice_id:
                        logger.info(f"[Cartesia] Auto-selected Indian voice: {v.get('name')} ({self._cartesia_voice_id})")
                        return self._cartesia_voice_id
            for v in voices or []:
                if (v.get("language") or "").lower().startswith("en") and v.get("id"):
                    self._cartesia_voice_id = v["id"]
                    logger.info(f"[Cartesia] Auto-selected English voice: {v.get('name')} ({self._cartesia_voice_id})")
                    return self._cartesia_voice_id
        except Exception as e:
            logger.debug(f"[Cartesia] Voice auto-discovery skipped: {e}")
        return ""

    def _synthesize_cartesia_pcm(self, clean_text: str) -> bytes:
        """Synthesizes 44.1kHz 16-bit mono PCM via Cartesia Sonic REST API."""
        api_key = os.getenv("CARTESIA_API_KEY", "").strip()
        if not api_key:
            return b""
        voice_id = self._resolve_cartesia_voice_id(api_key)
        if not voice_id:
            return b""
        model_id = os.getenv("CARTESIA_MODEL_ID", "sonic-2").strip() or "sonic-2"
        payload = {
            "model_id": model_id,
            "transcript": clean_text,
            "voice": {"mode": "id", "id": voice_id},
            "language": "en",
            "output_format": {
                "container": "raw",
                "encoding": "pcm_s16le",
                "sample_rate": self.sample_rate,
            },
        }
        try:
            req = urllib.request.Request(
                "https://api.cartesia.ai/tts/bytes",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "X-API-Key": api_key,
                    "Cartesia-Version": "2025-04-16",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                raw_pcm = resp.read()
            if raw_pcm:
                return self._finalize_pcm(raw_pcm)
        except Exception as e:
            logger.warning(f"[Cartesia] TTS error, falling back to Edge-TTS: {e}")
        return b""

    def speak_text_to_pcm(self, text: str) -> bytes:
        """Generates raw 44.1kHz 16-bit mono PCM bytes safely from any thread with natural speech normalization."""
        clean_text = clean_speech_text(text)
        if not clean_text:
            return b""
        cartesia_pcm = self._synthesize_cartesia_pcm(clean_text)
        if cartesia_pcm:
            return cartesia_pcm
        result_holder = [b"", None]

        def _worker():
            try:
                async def _gen():
                    voices_to_try = [self.voice]
                    for fallback in ["en-IN-NeerjaNeural", "en-US-AvaMultilingualNeural", "en-US-JennyNeural"]:
                        if fallback != self.voice and fallback not in voices_to_try:
                            voices_to_try.append(fallback)

                    last_err = None
                    for v in voices_to_try:
                        try:
                            communicate = edge_tts.Communicate(clean_text, v, rate=self.rate, pitch=self.pitch)
                            mp3_bytes = bytearray()
                            async def _stream():
                                async for chunk in communicate.stream():
                                    if chunk["type"] == "audio":
                                        mp3_bytes.extend(chunk["data"])
                            # Scale timeout for longer multi-sentence replies so Edge-TTS stays on the natural neural voice
                            primary_to = 6.0 if len(clean_text) > 180 else 4.0
                            voice_timeout = primary_to if v == self.voice else 3.5
                            await asyncio.wait_for(_stream(), timeout=voice_timeout)
                            if mp3_bytes:
                                return bytes(mp3_bytes)
                        except Exception as e:
                            last_err = e
                            continue
                    if last_err:
                        raise last_err
                    return b""

                result_holder[0] = asyncio.run(_gen())
            except Exception as err:
                result_holder[1] = err

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        outer_timeout = 12.0 if len(clean_text) > 180 else 8.0
        t.join(timeout=outer_timeout)

        mp3_bytes = result_holder[0]
        if not mp3_bytes:
            logger.info("[TTS Engine] Edge-TTS timed out or congested; using instant local SAPI voice.")
            return self._synthesize_local_fallback(clean_text)

        try:
            container = av.open(io.BytesIO(mp3_bytes))
            resampler = av.AudioResampler(format="s16", layout="mono", rate=self.sample_rate)
            chunks = []
            for frame in container.decode(audio=0):
                for out_frame in resampler.resample(frame):
                    chunks.append(out_frame.to_ndarray().reshape(-1).astype(np.int16).tobytes())
            for out_frame in resampler.resample(None):
                chunks.append(out_frame.to_ndarray().reshape(-1).astype(np.int16).tobytes())
            container.close()
            raw_pcm = b"".join(chunks)
            if not raw_pcm:
                return self._synthesize_local_fallback(clean_text)
            return self._finalize_pcm(raw_pcm)
        except Exception as e:
            logger.warning(f"PCM decode error: {e}, falling back to local SAPI.")
            return self._synthesize_local_fallback(clean_text)

    def _synthesize_local_fallback(self, text: str) -> bytes:
        """Instant zero-network local TTS fallback using Windows SAPI when Edge TTS is congested.
        Strictly locked to high-clarity female voices (Microsoft Zira / Hazel) to ensure gender consistency."""
        try:
            import pyttsx3, tempfile
            engine = pyttsx3.init()
            engine.setProperty("rate", 175)

            # Ensure the voice is ALWAYS female (Zira / Hazel / female token)
            try:
                voices = engine.getProperty("voices")
                selected_voice = None
                for v in voices:
                    v_name = (v.name or "").lower()
                    v_id = (v.id or "").lower()
                    if "zira" in v_name or "zira" in v_id:
                        selected_voice = v.id
                        break
                if not selected_voice:
                    for v in voices:
                        v_name = (v.name or "").lower()
                        v_id = (v.id or "").lower()
                        if "hazel" in v_name or "hazel" in v_id or "female" in v_name or "female" in v_id:
                            selected_voice = v.id
                            break
                if selected_voice:
                    engine.setProperty("voice", selected_voice)
            except Exception as ve:
                logger.warning(f"Could not enforce female voice in pyttsx3: {ve}")

            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tmp_path = tf.name
            engine.save_to_file(text, tmp_path)
            engine.runAndWait()
            container = av.open(tmp_path)
            resampler = av.AudioResampler(format="s16", layout="mono", rate=self.sample_rate)
            chunks = []
            for frame in container.decode(audio=0):
                for out_frame in resampler.resample(frame):
                    chunks.append(out_frame.to_ndarray().reshape(-1).astype(np.int16).tobytes())
            for out_frame in resampler.resample(None):
                chunks.append(out_frame.to_ndarray().reshape(-1).astype(np.int16).tobytes())
            container.close()
            try:
                os.remove(tmp_path)
            except Exception:
                pass
            return b"".join(chunks)
        except Exception as e:
            logger.error(f"Local SAPI fallback error: {e}")
            return b""

    def play_pcm_local(self, pcm: bytes):
        """Plays already-synthesized PCM locally cleanly without overlap."""
        if not pcm:
            return
        with self._play_lock:
            try:
                arr = np.frombuffer(pcm, dtype=np.int16)
                sd.play(arr, samplerate=self.sample_rate, blocking=True)
            except Exception as e:
                logger.error(f"Local playback error: {e}")

    def stop_local(self):
        """Immediately aborts any active local audio playback."""
        try:
            sd.stop()
        except Exception as e:
            logger.debug(f"Local playback stop note: {e}")

    def speak_live(self, text: str):
        if not text or not text.strip():
            return
        pcm = self.speak_text_to_pcm(text)
        self.play_pcm_local(pcm)
