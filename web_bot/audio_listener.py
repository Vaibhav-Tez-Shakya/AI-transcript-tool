"""
Cruz Scribe - Precision Dual-Stream Audio Listener
Captures local microphone and remote attendee loopback cleanly using WASAPI 16kHz.
Uses 4 parallel STT workers so live transcription & Google Sheets sync stay real-time (~1-2s),
locks speaker at onset, cancels host echo via rolling ring buffer, and prevents prompt hallucinations.
"""

import os
import re
import io
import time
import wave
import json
import queue
import difflib
import logging
import urllib.parse
import urllib.request
import threading
from collections import deque
import numpy as np
try:
    import pyaudiowpatch as pyaudio
except ImportError:
    pyaudio = None
from dotenv import load_dotenv
from google import genai
from google.genai import types
from groq import Groq

load_dotenv()
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", ".env"))

logger = logging.getLogger("AudioListener")

SAMPLE_RATE = 16000
CHUNK_FRAMES = 1024
SILENCE_THRESHOLD_RMS = 150
MAX_SILENCE_CHUNKS = 6
MIN_SPEECH_SECONDS = 0.5
# Longest audio sent to speech-to-text at once. Shorter means lines arrive sooner when there is no pause.
MAX_SPEECH_SECONDS = float(os.getenv("MAX_SPEECH_SECONDS", "12.0"))
STT_WORKERS = 2
GEMINI_MODEL = os.getenv("GEMINI_STT_MODEL", "gemini-3.5-flash-lite")
GEMINI_COOLDOWN_SEC = 60.0
# Lines of 1-2 words from Deepgram are kept only if its confidence is at least this value.
DEEPGRAM_SHORT_MIN_CONF = float(os.getenv("DEEPGRAM_SHORT_MIN_CONF", "0.7"))
# Per-thread holder for the confidence of the last Deepgram result (transcription runs in several threads).
_dg_tls = threading.local()

class STTRateLimiter:
    """
    Thread-safe Token-Bucket Rate Limiter to completely eliminate Groq HTTP 429.
    Enforces a ceiling of max_per_minute requests and spacing between calls.
    """
    def __init__(self, max_per_minute: int = 18, min_interval_seconds: float = 1.8):
        self.max_per_minute = max_per_minute
        self.min_interval = min_interval_seconds
        self.lock = threading.Lock()
        self.call_history = []
        self.last_call_time = 0.0

    def try_acquire(self) -> bool:
        with self.lock:
            now = time.time()
            self.call_history = [t for t in self.call_history if (now - t) < 60.0]
            if len(self.call_history) >= self.max_per_minute:
                return False
            if (now - self.last_call_time) < self.min_interval:
                return False
            self.call_history.append(now)
            self.last_call_time = now
            return True


class DualAudioListener:
    def __init__(
        self,
        on_transcript_callback,
        speaker_resolver=None,
        participants_provider=None,
        use_browser_audio: bool = False
    ):
        self.groq_rate_limiter = STTRateLimiter(max_per_minute=20, min_interval_seconds=1.2)
        self.gemini_rate_limiter = STTRateLimiter(max_per_minute=15, min_interval_seconds=0.8)
        self.cpu_whisper_lock = threading.Lock()
        self.on_transcript_callback = on_transcript_callback
        self.speaker_resolver = speaker_resolver
        self.participants_provider = participants_provider
        self.is_listening = False
        self._capture_done = threading.Event()   # set when the capture loop has flushed its buffers and exited
        self._stt_threads = []
        self.stopping = False                     # set by stop_listening(); blocks new answers during shutdown
        self.is_bot_speaking = False
        self._bot_quiet_until = 0.0

        self.audio_queue = queue.Queue()
        self.transcribe_queue = queue.Queue()

        self._pyaudio_instance = None
        self._mic_stream = None
        self._loopback_stream = None

        self._recent_mic_windows = deque(maxlen=40)
        self._recent_mic_texts = deque(maxlen=30)
        self._recent_lb_texts = deque(maxlen=40)
        self._mic_lock = threading.Lock()
        self._meeting_start_epoch = time.time()

        self._lb_resampler = None
        self._lb_rate = 16000
        self._lb_channels = 2
        self.use_browser_audio = use_browser_audio
        self._browser_pcm_buf = bytearray()

        gemini_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        self.gemini_client = genai.Client(api_key=gemini_key) if gemini_key else None

        groq_key = os.getenv("GROQ_API_KEY")
        self.groq_client = Groq(api_key=groq_key) if groq_key else None
        self._groq_lock = threading.Lock()
        self._last_groq_ts = 0.0
        self._groq_cooldown_until = 0.0

        self.deepgram_key = os.getenv("DEEPGRAM_API_KEY")
        self._deepgram_cooldown_until = 0.0


    def push_remote_pcm(self, pcm_bytes: bytes):
        """Feed 16kHz mono int16 PCM directly from the browser's WebRTC remote audio tracks."""
        if not self.is_listening or not pcm_bytes:
            return
        self._browser_pcm_buf.extend(pcm_bytes)
        frame_bytes = CHUNK_FRAMES * 2
        while len(self._browser_pcm_buf) >= frame_bytes:
            chunk = bytes(self._browser_pcm_buf[:frame_bytes])
            del self._browser_pcm_buf[:frame_bytes]
            self.audio_queue.put(("loopback", chunk))

    def set_bot_speaking(self, speaking: bool):
        self.is_bot_speaking = speaking
        if speaking:
            self._bot_quiet_until = time.time() + 1.0
        else:
            # Guard extended 600ms tail after playback so residual soundcard/headphone buffer drains cleanly
            self._bot_quiet_until = time.time() + 0.60

    def _in_bot_guard(self) -> bool:
        return self.is_bot_speaking or (time.time() < self._bot_quiet_until)

    def start_listening(self):
        self.is_listening = True
        self._meeting_start_epoch = time.time()
        logger.info("Precision Dual-Stream Audio Listener active.")
        self._open_streams()
        self._capture_done.clear()
        self._stt_threads = []
        threading.Thread(target=self._process_audio_loop, daemon=True).start()
        for idx in range(STT_WORKERS):
            t = threading.Thread(target=self._transcribe_worker, name=f"STTWorker-{idx}", daemon=True)
            t.start()
            self._stt_threads.append(t)

    def wait_until_stopped(self, timeout: float = 20.0):
        """Block until the capture loop has flushed its buffers and the STT workers have finished."""
        deadline = time.time() + timeout
        self._capture_done.wait(timeout)
        for t in self._stt_threads:
            t.join(max(0.0, deadline - time.time()))

    def stop_listening(self):
        self.stopping = True
        self.is_listening = False
        try:
            if self._mic_stream:
                self._mic_stream.stop_stream()
                self._mic_stream.close()
            if self._loopback_stream:
                self._loopback_stream.stop_stream()
                self._loopback_stream.close()
            if self._pyaudio_instance:
                self._pyaudio_instance.terminate()
        except Exception:
            pass

    def _find_mic_index(self, name: str):
        """Return the input device index whose name contains `name` (case-insensitive), or None for the Windows default."""
        if not name:
            return None
        for i in range(self._pyaudio_instance.get_device_count()):
            info = self._pyaudio_instance.get_device_info_by_index(i)
            if info.get("maxInputChannels", 0) > 0 and name.lower() in info.get("name", "").lower():
                return i
        logger.warning(f"MIC_DEVICE_NAME '{name}' not found among input devices; using the Windows default microphone.")
        return None

    def _open_streams(self):
        if pyaudio is None:
            self._pyaudio_instance = None
            self._mic_stream = None
            if self.use_browser_audio:
                logger.info("Remote audio mode: In-Browser WebRTC capture active (PyAudio not required).")
            else:
                logger.warning("pyaudiowpatch is not installed; OS mic/loopback streams unavailable.")
            return

        self._pyaudio_instance = pyaudio.PyAudio()

        # ROOM_MIC=on (default) reads the laptop mic: the operator's own voice and people in the room.
        # ROOM_MIC=off reads only the meeting audio (loopback).
        room_mic_on = os.getenv("ROOM_MIC", "on").strip().lower() not in ("off", "0", "false", "no")
        self._mic_stream = None
        if not room_mic_on:
            logger.info("Room mic is OFF (ROOM_MIC=off): using meeting audio only.")
        try:
            def mic_callback(in_data, frame_count, time_info, status):
                if self.is_listening:
                    self.audio_queue.put(("mic", in_data))
                return (None, pyaudio.paContinue)

            if room_mic_on:
                mic_index = self._find_mic_index(os.getenv("MIC_DEVICE_NAME", "").strip())
                self._mic_stream = self._pyaudio_instance.open(
                    format=pyaudio.paInt16,
                    channels=1,
                    rate=SAMPLE_RATE,
                    input=True,
                    input_device_index=mic_index,
                    frames_per_buffer=CHUNK_FRAMES,
                    stream_callback=mic_callback
                )
                try:
                    mic_info = (self._pyaudio_instance.get_device_info_by_index(mic_index) if mic_index is not None
                                else self._pyaudio_instance.get_default_input_device_info())
                    mic_name = mic_info.get("name", "unknown")
                except Exception:
                    mic_name = "unknown"
                logger.info(f"Microphone opened at 16kHz. Device: {mic_name}")
        except Exception as e:
            logger.error(f"Failed to open mic stream: {e}")

        if self.use_browser_audio:
            logger.info("Remote audio mode: In-Browser WebRTC capture active (isolated to bot's current Zoom room).")
        else:
            try:
                default_loopback = self._pyaudio_instance.get_default_wasapi_loopback()
                if default_loopback:
                    lb_rate = int(default_loopback["defaultSampleRate"])
                    lb_channels = int(default_loopback["maxInputChannels"])
                    self._lb_rate = lb_rate
                    self._lb_channels = lb_channels

                    try:
                        import av
                        self._lb_resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
                        logger.info(f"Initialized high-fidelity PyAV AudioResampler: {lb_rate}Hz ({lb_channels}ch) -> {SAMPLE_RATE}Hz mono.")
                    except Exception as res_err:
                        logger.warning(f"PyAV resampler init notice: {res_err}")
                        self._lb_resampler = None

                    def lb_callback(in_data, frame_count, time_info, status):
                        if self.is_listening:
                            self.audio_queue.put(("loopback_raw", in_data))
                        return (None, pyaudio.paContinue)

                    self._loopback_stream = self._pyaudio_instance.open(
                        format=pyaudio.paInt16,
                        channels=lb_channels,
                        rate=lb_rate,
                        input=True,
                        input_device_index=default_loopback["index"],
                        frames_per_buffer=CHUNK_FRAMES,
                        stream_callback=lb_callback
                    )
                    logger.info(f"Loopback stream opened on {default_loopback['name']} ({lb_rate}Hz, {lb_channels}ch).")
                else:
                    logger.warning("No loopback device found; remote audio will rely on fallback.")
            except Exception as e:
                logger.error(f"Failed to open loopback stream: {e}")

    def _resample_loopback_chunk(self, raw_bytes: bytes) -> bytes:
        """Converts raw loopback audio (e.g. 48kHz stereo) into pristine 16kHz mono without metallic aliasing."""
        if not raw_bytes:
            return b""
        if self._lb_rate == SAMPLE_RATE and self._lb_channels == 1:
            return raw_bytes

        if self._lb_resampler is not None:
            try:
                import av
                layout = "mono" if self._lb_channels == 1 else ("stereo" if self._lb_channels == 2 else f"{self._lb_channels} channels")
                arr = np.frombuffer(raw_bytes, dtype=np.int16).reshape(1, -1)
                frame = av.AudioFrame.from_ndarray(arr, format="s16", layout=layout)
                frame.sample_rate = self._lb_rate
                out_frames = self._lb_resampler.resample(frame)
                if out_frames:
                    return b"".join(f.to_ndarray().tobytes() for f in out_frames)
                return b""
            except Exception as e:
                logger.debug(f"PyAV resample chunk error: {e}")

        # High-fidelity fallback if av resampler is unavailable
        samples = np.frombuffer(raw_bytes, dtype=np.int16)
        if self._lb_channels > 1:
            samples = samples.reshape(-1, self._lb_channels).mean(axis=1).astype(np.int16)
        if self._lb_rate != SAMPLE_RATE:
            ratio = self._lb_rate / SAMPLE_RATE
            if abs(ratio - round(ratio)) < 1e-4:
                step = int(round(ratio))
                trimmed_len = (len(samples) // step) * step
                if trimmed_len > 0:
                    samples = samples[:trimmed_len].reshape(-1, step).mean(axis=1).astype(np.int16)
            else:
                n_out = int(len(samples) * SAMPLE_RATE / self._lb_rate)
                if n_out > 0:
                    x_old = np.linspace(0, 1, len(samples))
                    x_new = np.linspace(0, 1, n_out)
                    samples = np.interp(x_new, x_old, samples).astype(np.int16)
        return samples.tobytes()

    def _safe_resolve_speaker(self, start_epoch=None, end_epoch=None):
        if not self.speaker_resolver:
            return None
        try:
            if start_epoch is not None and end_epoch is not None:
                try:
                    name = self.speaker_resolver(start_epoch, end_epoch)
                except TypeError:
                    name = self.speaker_resolver(start_epoch)
            else:
                try:
                    name = self.speaker_resolver(start_epoch)
                except TypeError:
                    name = self.speaker_resolver()
            if name and not any(x in name.lower() for x in ["cruz scribe", "you"]):
                return name
        except Exception:
            pass
        return None

    def _record_mic_window(self, onset_epoch: float, end_epoch: float):
        with self._mic_lock:
            self._recent_mic_windows.append((onset_epoch, end_epoch))

    def _is_loopback_echo(self, onset_epoch: float, clean_text: str) -> bool:
        if not clean_text:
            return False
        # Never discard bot commands as echo
        c_low = clean_text.lower()
        if any(w in c_low for w in ("cruz", "cruise", "scribe", "hey cruz", "cruz scribe")):
            return False
        c_low = clean_text.lower().strip()
        words_c = {w.strip(".,?!'\"") for w in c_low.split() if len(w.strip(".,?!'\"")) >= 2}
        c_bare = c_low.strip(".,?!'\"")
        with self._mic_lock:
            for m_epoch, m_text in self._recent_mic_texts:
                dt = abs(onset_epoch - m_epoch)
                if dt < 2.5 and len(c_bare) >= 3 and c_bare == m_text.strip(".,?!'\""):
                    return True
                if dt < 5.0:
                    if len(c_low) >= 6 and (c_low == m_text or (len(c_low) >= 10 and (c_low in m_text or m_text in c_low))):
                        return True
                    words_m = {w.strip(".,?!'\"") for w in m_text.split() if len(w.strip(".,?!'\"")) >= 3}
                    if len(words_c) >= 3 and len(words_m) >= 3 and len(words_c & words_m) >= 3:
                        return True
        return False

    def _process_audio_loop(self):
        mic_buffer = []
        remote_buffer = []
        mic_preroll = deque(maxlen=10)     # ~640ms pre-roll to preserve initial consonants (c, s, p, t, h)
        remote_preroll = deque(maxlen=10)
        mic_silence = 0
        remote_silence = 0
        mic_active = False
        mic_noise_floor = 100.0   # running estimate of the room mic's background noise (RMS)
        mic_rms_hist = deque(maxlen=40)  # ~2.5s rolling window for quietest-20% baseline
        remote_active = False
        mic_start_ts = None
        mic_start_epoch = 0.0
        remote_start_ts = None
        remote_start_epoch = 0.0
        remote_locked_speaker = None
        max_chunks = int((MAX_SPEECH_SECONDS * SAMPLE_RATE) / CHUNK_FRAMES)

        while self.is_listening:
            try:
                stream_type, chunk = self.audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            if stream_type == "loopback_raw":
                chunk = self._resample_loopback_chunk(chunk)
                if not chunk:
                    continue
                stream_type = "loopback"

            samples = np.frombuffer(chunk, dtype=np.int16)
            rms = np.sqrt(np.mean(samples.astype(np.float64) ** 2))

            if stream_type == "mic":
                # Rolling 20th-percentile baseline: always learns true room/fan noise even if mic_active is True,
                # so pauses close the chunk in ~0.4s instead of freezing at 100 RMS and hitting the 12s cap.
                mic_rms_hist.append(rms)
                if len(mic_rms_hist) >= 8:
                    sorted_rms = sorted(mic_rms_hist)
                    mic_noise_floor = min(sorted_rms[len(sorted_rms) // 5], 1000.0)
                mic_threshold = max(SILENCE_THRESHOLD_RMS, min(mic_noise_floor * 2.0, 1500.0))
                if rms > mic_threshold:
                    if not mic_active:
                        mic_active = True
                        mic_start_ts = time.strftime("%H:%M:%S")
                        mic_start_epoch = time.time()
                        self._record_mic_window(mic_start_epoch, mic_start_epoch + 1.5)
                        mic_buffer = list(mic_preroll)
                        mic_preroll.clear()
                    mic_silence = 0
                    mic_buffer.append(chunk)
                    if len(mic_buffer) >= max_chunks:
                        end_epoch = time.time()
                        logger.info(f"[Room Mic] Chunk hit {MAX_SPEECH_SECONDS:.0f}s cap (rms={rms:.0f}, floor={mic_noise_floor:.0f}, thr={mic_threshold:.0f})")
                        self._record_mic_window(mic_start_epoch, end_epoch)
                        self._queue_transcription(b"".join(mic_buffer), True, mic_start_ts, mic_start_epoch, None)
                        mic_buffer = []
                        mic_start_ts = time.strftime("%H:%M:%S")
                        mic_start_epoch = end_epoch
                elif mic_active:
                    mic_buffer.append(chunk)
                    mic_silence += 1
                    if mic_silence > MAX_SILENCE_CHUNKS:
                        end_epoch = time.time()
                        self._record_mic_window(mic_start_epoch, end_epoch)
                        self._queue_transcription(b"".join(mic_buffer), True, mic_start_ts, mic_start_epoch, None)
                        mic_buffer = []
                        mic_silence = 0
                        mic_active = False
                        mic_start_ts = None
                else:
                    mic_preroll.append(chunk)
            else:
                # STRICT BOT LOOPBACK SUPPRESSION:
                # Loopback captures everything playing out of the host PC's audio output.
                # When the bot is actively speaking into Zoom (or during the post-speech hardware drain window),
                # loopback is guaranteed to contain the bot's own synthesized audio.
                # Discarding unconditionally prevents the bot from ever recording itself or falsely
                # attributing its own spoken answers to attendees in the transcript.
                if self._in_bot_guard():
                    remote_preroll.clear()
                    remote_buffer = []
                    remote_active = False
                    remote_silence = 0
                    remote_locked_speaker = None
                    continue

                if rms > SILENCE_THRESHOLD_RMS:
                    if not remote_active:
                        remote_active = True
                        remote_start_ts = time.strftime("%H:%M:%S")
                        remote_start_epoch = time.time()
                        remote_locked_speaker = self._safe_resolve_speaker(remote_start_epoch)
                        remote_buffer = list(remote_preroll)
                        remote_preroll.clear()
                    elif not remote_locked_speaker and len(remote_buffer) % 8 == 0:
                        remote_locked_speaker = self._safe_resolve_speaker(time.time())
                    elif remote_locked_speaker and len(remote_buffer) >= 16 and len(remote_buffer) % 8 == 0:
                        curr_spk = self._safe_resolve_speaker(time.time())
                        if curr_spk and curr_spk != remote_locked_speaker and curr_spk not in ("Participant", "Attendee"):
                            if getattr(self, "_handover_cand", None) == curr_spk:
                                # Overlap / speaker switch detected without pause: flush previous speaker's chunk
                                end_epoch = time.time()
                                self._queue_transcription(b"".join(remote_buffer), False, remote_start_ts, remote_start_epoch, remote_locked_speaker)
                                remote_buffer = []
                                remote_start_ts = time.strftime("%H:%M:%S")
                                remote_start_epoch = end_epoch
                                remote_locked_speaker = curr_spk
                                self._handover_cand = None
                            else:
                                self._handover_cand = curr_spk
                        else:
                            self._handover_cand = None
                    remote_silence = 0
                    remote_buffer.append(chunk)
                    if len(remote_buffer) >= max_chunks:
                        end_epoch = time.time()
                        final_spk = self._safe_resolve_speaker(remote_start_epoch, end_epoch) or remote_locked_speaker or self._safe_resolve_speaker()
                        self._queue_transcription(b"".join(remote_buffer), False, remote_start_ts, remote_start_epoch, final_spk)
                        remote_buffer = []
                        remote_start_ts = time.strftime("%H:%M:%S")
                        remote_start_epoch = time.time()
                        remote_locked_speaker = self._safe_resolve_speaker(remote_start_epoch)
                elif remote_active:
                    remote_buffer.append(chunk)
                    remote_silence += 1
                    if remote_silence > MAX_SILENCE_CHUNKS:
                        end_epoch = time.time()
                        final_spk = self._safe_resolve_speaker(remote_start_epoch, end_epoch) or remote_locked_speaker or self._safe_resolve_speaker()
                        self._queue_transcription(b"".join(remote_buffer), False, remote_start_ts, remote_start_epoch, final_spk)
                        remote_buffer = []
                        remote_silence = 0
                        remote_active = False
                        self._handover_cand = None
                        remote_start_ts = None
                        remote_locked_speaker = None
                else:
                    remote_preroll.append(chunk)

        # Capture stopped: send any speech still in the buffers so the last sentence is not lost.
        try:
            if mic_buffer:
                self._queue_transcription(b"".join(mic_buffer), True, mic_start_ts, mic_start_epoch, None)
            if remote_buffer:
                self._queue_transcription(b"".join(remote_buffer), False, remote_start_ts, remote_start_epoch, remote_locked_speaker)
        finally:
            self._capture_done.set()

    def _in_mic_window(self, onset_epoch: float) -> bool:
        with self._mic_lock:
            for m_start, m_end in self._recent_mic_windows:
                if (m_start - 0.4) <= onset_epoch <= (m_end + 1.4):
                    return True
        return False

    def _queue_transcription(self, pcm_bytes: bytes, is_local: bool, start_ts: str, onset_epoch: float, locked_speaker: str):
        min_bytes = int(SAMPLE_RATE * 2 * MIN_SPEECH_SECONDS)
        if len(pcm_bytes) < min_bytes:
            return
        arr = np.frombuffer(pcm_bytes, dtype=np.int16)
        if arr.size == 0:
            return
        peak = float(np.max(np.abs(arr)))
        rms = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2)))
        # Strictly reject ambient hiss, fan noise, and empty silence to stop Whisper hallucination
        if peak < 500.0 or rms < 170.0:
            return
        self.transcribe_queue.put((pcm_bytes, is_local, start_ts, onset_epoch, locked_speaker))

    def _get_whisper_model(self):
        lock = getattr(self, "_whisper_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._whisper_lock = lock
        with lock:
            wm = getattr(self, "_whisper_model", None)
            if wm is None:
                from faster_whisper import WhisperModel
                logger.info("Loading local offline faster-whisper (base, int8 CPU)...")
                wm = WhisperModel("base", device="cpu", compute_type="int8", cpu_threads=4, local_files_only=True)
                self._whisper_model = wm
            return wm

    def _transcribe_with_whisper(self, pcm_bytes: bytes) -> str:
        try:
            wm = self._get_whisper_model()
            audio_f32 = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            segs, info = wm.transcribe(
                audio_f32,
                beam_size=1,
                task="transcribe",
                language="en",
                vad_filter=True,
                vad_parameters=dict(min_silence_duration_ms=400),
                condition_on_previous_text=False,
                repetition_penalty=1.2,
                no_repeat_ngram_size=2,
            )
            parts = []
            for s in segs:
                if getattr(s, "no_speech_prob", 0.0) > 0.60:
                    continue
                if s.text and s.text.strip():
                    parts.append(s.text.strip())
            return " ".join(parts).strip()
        except Exception as e:
            logger.error(f"Local faster-whisper fallback error: {e}")
            return ""

    @staticmethod
    def _romanize_devanagari(text: str) -> str:
        """Transliterates any Devanagari Hindi text to clean Roman script (Hinglish)."""
        if not text or not any('\u0900' <= ch <= '\u097F' for ch in text):
            return text

        common_words = {
            "लेकिन": "lekin", "बीच": "beech", "में": "mein", "और": "aur", "भी": "bhi",
            "तो": "toh", "हो": "ho", "गया": "gaya", "गई": "gayi", "गए": "gaye",
            "कर": "kar", "रहा": "raha", "रही": "rahi", "रहे": "rahe", "हूँ": "hoon",
            "है": "hai", "हैं": "hain", "था": "tha", "थी": "thi", "थे": "the",
            "बात": "baat", "करता": "karta", "करती": "karti", "करते": "karte",
            "चलो": "chalo", "क्या": "kya", "कौन": "kaun", "कहाँ": "kahan",
            "कब": "kab", "कैसे": "kaise", "बताओ": "batao", "सुनो": "suno",
            "काम": "kaam", "कल": "kal", "आज": "aaj", "हम": "hum", "आप": "aap",
            "वाला": "wala", "वाली": "wali", "वाले": "wale", "सब": "sab",
            "नहीं": "nahi", "करना": "karna", "करो": "karo", "किया": "kiya",
            "कुछ": "kuch", "कोई": "koi", "क्यों": "kyun", "ठीक": "theek",
            "हाँ": "haan", "हां": "haan", "यह": "yeh", "वह": "woh",
            "मत": "mat", "देना": "dena", "दो": "do", "लेना": "lena", "लो": "lo"
        }

        deva_chars = {
            'अ': 'a', 'आ': 'aa', 'इ': 'i', 'ई': 'ee', 'उ': 'u', 'ऊ': 'oo', 'ऋ': 'ri',
            'ए': 'e', 'ऐ': 'ai', 'ओ': 'o', 'औ': 'au', 'ऑ': 'o', 'ऍ': 'e', 'अं': 'an', 'अः': 'ah',
            'क': 'k', 'ख': 'kh', 'ग': 'g', 'घ': 'gh', 'ङ': 'ng',
            'च': 'ch', 'छ': 'chh', 'ज': 'j', 'झ': 'jh', 'ञ': 'ny',
            'ट': 't', 'ठ': 'th', 'ड': 'd', 'ढ': 'dh', 'ण': 'n',
            'त': 't', 'थ': 'th', 'द': 'd', 'ध': 'dh', 'न': 'n',
            'प': 'p', 'फ': 'ph', 'ब': 'b', 'भ': 'bh', 'म': 'm',
            'य': 'y', 'र': 'r', 'ल': 'l', 'व': 'v', 'श': 'sh', 'ष': 'sh', 'स': 's', 'ह': 'h',
            'ा': 'a', 'ि': 'i', 'ी': 'ee', 'ु': 'u', 'ू': 'oo', 'ृ': 'ri',
            'े': 'e', 'ै': 'ai', 'ो': 'o', 'ौ': 'au', 'ॉ': 'o', 'ॅ': 'e', 'ं': 'n', 'ँ': 'n', '्': '',
            '़': '', '।': '.', '॥': '.',
            '०': '0', '१': '1', '२': '2', '३': '3', '४': '4', '५': '5', '६': '6', '७': '7', '८': '8', '९': '9'
        }
        consonants = set('कखगघङचछजझञटठडढणतथदधनपफबभमयरलवशषसह')
        # Exclude anusvara/candrabindu so consonant+ं gets 'a' (e.g. बंद -> band, पंख -> pankh)
        vowel_matras = set('ािीुूृेैोौॉॅ्')

        words = text.split()
        res = []
        for w in words:
            clean_w = w.strip(".,?!:;'\"")
            prefix = w[:len(w) - len(w.lstrip(".,?!:;'\""))]
            suffix = w[len(w.rstrip(".,?!:;'\"")):]
            if clean_w in common_words:
                res.append(prefix + common_words[clean_w] + suffix)
                continue
            clean_w = clean_w.replace('़', '')
            out = []
            n = len(clean_w)
            for i, c in enumerate(clean_w):
                if c in deva_chars:
                    rom = deva_chars[c]
                    if c in consonants:
                        nxt = clean_w[i+1] if i + 1 < n else ''
                        if nxt not in vowel_matras and i + 1 < n:
                            rom += 'a'
                    out.append(rom)
                else:
                    out.append(c)
            res.append(prefix + "".join(out) + suffix)
        return " ".join(res).strip()

    @staticmethod
    def _clean_transcript_text(text: str) -> str:
        if not text:
            return ""

        # Romanize any Devanagari Hindi text to clean Roman Hinglish first
        text = DualAudioListener._romanize_devanagari(text)

        # Keep only English (Latin letters) and Hindi (Devanagari). Any other character means the
        # speech model guessed a language we do not use (Telugu, Hebrew, Spanish accents, etc.).
        allowed_extra = "‘’“”–—…"
        if any(ord(ch) > 127 and not ("ऀ" <= ch <= "ॿ") and ch not in allowed_extra for ch in text):
            return ""
        # Drop lines built from common Spanish, Portuguese, or Turkish words (the speech model guesses these on noise).
        # Only words that are not used in Hindi or Hinglish (no "yani", "tamam", "sim", "bien", "nao").
        foreign_words = {"muy", "bueno", "buena", "gracias", "hola", "cosa", "porque", "alo",
                         "evet", "hayir", "obrigado", "entonces", "vamos",
                         "palabras", "seducir", "embarcado", "cargar", "cancelaran", "seis", "ayaya",
                         "verdad", "custamos", "consegue", "cantora",
                         "todo", "nunca", "cuando", "toca", "otras", "cosas", "saludado", "vaya", "usar", "pongo", "quede",
                         "claro", "recordarle", "donde", "vos", "segues", "instalar", "aque", "parecen", "venir",
                         "oui", "cest",
                         "benim", "babam", "niye", "mutlaka", "siz", "bulduk",
                         "echt", "lampe", "salazar", "haben", "termina", "dez", "cena",
                         # Indonesian / Malay (avoid words that Hinglish also uses, like "ya", "sudah", "sama")
                         "yang", "saya", "kamu", "tidak", "bahasa", "untuk", "dengan", "kalau", "tunggu", "juga",
                         "karena", "kenapa", "sayur", "haga", "perlu", "nggak", "tahu", "buat", "dialah", "bukan", "ketara", "sisi",
                         "kurang", "dudukan", "tumpung", "ibu", "guru"}
        if any(w in foreign_words for w in re.findall(r"[a-z]+", text.lower())):
            return ""

        # Reject any non-Latin foreign scripts (Cyrillic, Hangul, Arabic/Urdu, Bengali, Chinese Hanzi, Japanese, etc.)
        if re.search(r"[\u0400-\u04FF\uAC00-\uD7AF\u0600-\u06FF\u0980-\u09FF\u4E00-\u9FFF\u3040-\u30FF\u0E00-\u0E7F]", text):
            return ""

        # Reject foreign non-English/non-Hindi European diacritics or inverted punctuation (Turkish, Danish, Spanish, etc.)
        # Do NOT use re.IGNORECASE here because Turkish dotless-i (\u0131) Unicode-folds with ASCII 'i' under IGNORECASE!
        if re.search(r"[\u011E\u011F\u0131\u0130\u015E\u015F\u00D8\u00F8\u00C6\u00E6\u00C5\u00E5\u00BF\u00A1«»]", text):
            return ""

        # 1. Strip SRT subtitle arrows and timecode patterns before evaluating text
        text = re.sub(r"\d{1,2}:\d{2}(?::\d{2})?(?:[,\.]\d{1,3})?\s*(?:-->|->)\s*\d{1,2}:\d{2}(?::\d{2})?(?:[,\.]\d{1,3})?", "", text).strip()
        if not text:
            return ""

        raw_low = text.lower()

        subtitle_leak = re.search(
            r"(?:"
            r"subtitles?\s+by|"
            r"transcription\s+by|"
            r"transcript\s+by|"
            r"transcribed\s+by|"
            r"translated\s+by|"
            r"captioned\s+by|"
            r"captions?\s+by|"
            r"amara\.org|"
            r"\bamara\b|"
            r"castingwords|"
            r"rev\.com|"
            r"opensubtitles|"
            r"\b(?:eso)\b|"
            r"thank\s+you\s+for\s+watching|"
            r"thanks\s+for\s+watching|"
            r"please\s+subscribe|"
            r"like\s+and\s+subscribe|"
            r"welcome\s+back\s+to\s+my\s+channel|"
            r"see\s+you\s+in\s+the\s+next\s+video"
            r")",
            raw_low
        )
        if subtitle_leak:
            return ""

        # 2. Reject prompt leakage hallucinations from Whisper/Gemini immediately
        leak_phrases = (
            "discussing project updates", "project updates, action items",
            "action items, google", "google smeets", "google sheets, and notes",
            "cruz scribe meeting with", "terms and conditions", "terms & conditions",
            "meeting transcript", "scribe meeting transcript", "transcript with participants",
            "transcript of uttar pradesh", "scribe team meeting conversation",
            "project updates, notes and questions", "conversation, project updates",
            "scribe team meeting", "key topics", "key topic", "and hinglish",
            "akshay, and hinglish", "aksu, and hinglish", "cruz scribe meeting notes"
        )
        if any(lp in raw_low for lp in leak_phrases):
            return ""

        # Clean timestamps and subtitle arrows (e.g. "00:00,432 -> 00:05,252", ":00Kya", ":00 What", "-->")
        clean = re.sub(r"^\s*\d+\s*$", "", text, flags=re.MULTILINE)
        clean = re.sub(r"(?:\d{1,2}:)?\d{1,2}:\d{2}(?:[,\.]\d{1,3})?", "", clean)
        clean = re.sub(r":\d{2}(?=[a-zA-Z\s])", "", clean)
        clean = re.sub(r"^\s*:?\d{1,2}\s+", "", clean)
        clean = re.sub(r"(?:-->|->|-\s*>)", "", clean)
        clean = re.sub(r"^[\s\->:,.]+", "", clean)
        clean = clean.replace("[laughter]", "")
        # Remove control characters only; preserve English, Hindi, and regional scripts
        clean = re.sub(r"[\x00-\x1F\x7F]+", " ", clean)
        # 1. Normalize full wake-name variations with 'scribe' to "Cruz Scribe"
        clean = re.sub(
            r"\b(?:cruz|cruise|chris|crews|crew|crus|kruz|krooz|crooze|cross|key\s*clues?|key\s*cruz|eklooz|a\.?\s*kruz|kroz|croz)\s+(?:scribe|crying|cry|cribe|tribe|skribe)\b",
            "Cruz Scribe",
            clean,
            flags=re.IGNORECASE
        )
        # 2. Normalize greetings with Cruz (e.g. "Hey Cruz", "Hi Cruz", "Ok Cruz", "Hey, Rose")
        clean = re.sub(
            r"\b(hello|hey|hi|ok|okay|ask)[\s,]+(?:cruise|chris|kruz|crooze|krooz|krugman|groves|groove|clue\s*scribe|ek\s+raj|e\s+cruz|recruz|recruze|krups|key\s*clues?|key\s*cruz|eklooz|kroz|crews|rose)\b",
            r"\1 Cruz",
            clean,
            flags=re.IGNORECASE
        )
        # 2b. Hinglish phonetic mishearings of "Hey Cruz" (e.g. "ek roja", "egg rose", "ek rose", "ek roos", "ek cruz")
        clean = re.sub(
            r"\b(?:egg\s+rose|ek\s+rose|ek\s+roos|ek\s+rus|ek\s+roja|ek\s+roza|ek\s+cruz|hey\s*kruz|heycruz)\b",
            "Hey Cruz",
            clean,
            flags=re.IGNORECASE
        )
        clean = re.sub(
            r"\b(?:krush|krishi|cruze|kruze|kruz|krooz|crooz|croos|kruse|crus)\b",
            "Cruz",
            clean,
            flags=re.IGNORECASE,
        )
        clean = re.sub(r"\baskhar\b", "AskCruz", clean, flags=re.IGNORECASE)
        clean = re.sub(r"\bstail(?:a|e)?m(?:i|ai)ded\b", "tell me what", clean, flags=re.IGNORECASE)
        clean = re.sub(
            r"^\s*ek\s+ro[zj](?:\s*[.,?!]|\s+(?:tell|what|who|how|why|when|where|summarize|kya|kaun|batao)\b|$)",
            lambda m: "Hey Cruz" + m.group(0)[len(re.match(r"^\s*ek\s+ro[zj]", m.group(0), re.I).group(0)):],
            clean,
            flags=re.IGNORECASE
        )
        # 3. Normalize standalone phonetics/mishearings of Cruz to "Cruz" (never forcing "Scribe")
        clean = re.sub(
            r"\b(?:cruise|chris|crews|crus|cruez|kruz|kruze|krooz|crooze|croos|kroos|groos|groose|krugman|groves|necros|necroz|ecros|ecroz|ekros|ekroz|akruz|akrus|ek\s+raj|e\s+cruz|recruz|recruze|krups|ekruz|egroz|eklooz|kroz|key\s*clues?|key\s*cruz)\b",
            "Cruz",
            clean,
            flags=re.IGNORECASE
        )

        # Normalize Askcruz company variations (e.g. SCruz, s cruz, us Cruz, ask us, as cruz, ice cruz, ask rose, ask close)
        clean = re.sub(r"\b(?:scruz|s\s+cruz|us\s+cruz|ask\s+us|as\s+cruz|ice\s+cruz|ask\s+kruz|ask\s+cruise|ask\s*rose|ask\s*close|ask\s*gross)\b", "Askcruz", clean, flags=re.IGNORECASE)

        # Normalize CEO phonetic mishearings (e.g. Sea of Cruz / See of Cruz / C of Cruz -> CEO of Askcruz)
        clean = re.sub(r"\b(?:sea|see|c)\s+of\s+(?:cruz|askcruz|ask\s+cruz)\b", "CEO of Askcruz", clean, flags=re.IGNORECASE)
        clean = re.sub(r"\b(?:sea\s*o|see\s*o|c\s*o)\b", "CEO", clean, flags=re.IGNORECASE)


        # Normalize common technical acronym mishearings (e.g. QA)
        clean = re.sub(r"\b(?:queer|kia|cue\s*a)\s+part\b", "QA part", clean, flags=re.IGNORECASE)
        clean = re.sub(r"\bdoing\s+the\s+queer\b", "doing the QA", clean, flags=re.IGNORECASE)
        clean = re.sub(r"\b[a-zA-Z]{0,2}([a-zA-Z]{2,5})\1{2,}[a-zA-Z]*\b", "", clean, flags=re.IGNORECASE)
        clean = re.sub(r"\s+", " ", clean).strip()
        if len(clean) < 2:
            return ""
        low = clean.lower().strip()
        bare_low = low.strip(".,?!'\"")

        # 2. Reject timecodes and raw timestamps e.g. 00:00, 00:01, 00, 01, 3:03, 1000, zero zero
        if re.match(r"^\s*(?:\d+[:.,]?\d*|\d{1,2}:\d{2}(?::\d{2})?)\s*$", bare_low):
            return ""

        # Reject foreign language hallucination leaks (Polish, Spanish, Indonesian, Portuguese, Italian, Turkish, Danish)
        foreign_junk = {
            "terima kasih", "w poniedziałek", "niech", "niech się południowo", "znowu lewet lewci",
            "es cierto que", "hay dos ahí", "vai escorrer", "é cruz, vai", "i les tietes amb saltar-les coixant",
            "selamat malam", "ciao, grazie", "ciao", "eso va a", "mtumbulo", "está ahí", "sjubham ahí",
            "y envívala", "d'acord", "persevolu", "kereinira", "dal dengan", "kabe peser", "apsa, majjera",
            "key topics", "key topic", "diğer şu", "koçum bulço", "ele ia lhe", "man kan hoppe",
            "güney bedava", "mühim değil", "qué abuela", "ya sé justo", "gel buraya", "hegrus har en",
            "botijão", "intet mening", "medarbejder"
        }
        if any(fj in bare_low for fj in foreign_junk):
            return ""

        # 3. Reject junk, filler, and silence tokens
        junk = {
            "thanks for watching.", "thanks for watching", ".", "-", "terms", "terms.",
            "thank you.", "thank you", "music", "music.", "00:00", "00:01", "00", "01", "<noise>", "bye.", "bye", "you",
            "zero zero", "zero", "1000", "3:03", "shhh", "shh", "pfft", "pfft.", "shhh.", "shh.",
            "subtitles", "subtitles.", "amara.org", "amara", "i'm sorry.", "i'm sorry", "sorry.", "sorry",
            "beeping", "bang!", "bang", "good night, everybody.", "good night, everybody",
            "um...", "hmm.", "ah.", "oh.", "crika.", "vem.", "israe.", "a", "ha", "tha", "the",
            "stay away", "let it wait", "um", "uh", "so", "okay.", "okay", "ok.", "ok", "cool.", "cool",
            "key", "key topics", "key topic"
        }
        if low in junk or bare_low in junk:
            return ""

        # 4. Reject repeated word loops or Whisper hallucinations on low noise
        words = [w.strip(".,?!'\"") for w in low.split() if w.strip(".,?!'\"")]
        if words:
            # Catch consecutive duplicate words: e.g. "word, word, word"
            # Only three or more repeats in a row count as a loop. Two in a row ("bad bad", "haan haan") is normal Hindi.
            if re.search(r"\b([a-zA-Z]{3,})\b(?:\s*,?\s+\1\b){2,}", low):
                return ""
            if len(words) >= 5:
                top_freq = max(words.count(w) for w in set(words))
                if top_freq / len(words) >= 0.50:
                    return ""

        # Reject hallucinated lists of raw names with no conversational sentence structure (e.g. "Priyanshu Sinha, Ron J, Utkarsh Sharma.")
        # NEVER reject utterances addressed to Cruz or containing normal conversational verbs
        commas_count = clean.strip(",").count(",")
        if commas_count >= 2:
            is_bot_addr = any(w in clean.lower() for w in ("cruz", "scribe", "kruz", "cruise"))
            if not is_bot_addr:
                sentence_words = {
                    "is", "was", "are", "were", "did", "do", "does", "have", "has", "can",
                    "could", "will", "would", "to", "in", "on", "for", "with", "about", "the",
                    "a", "an", "that", "this", "we", "i", "you", "they", "he", "she", "said",
                    "say", "tell", "me", "hey", "something", "please", "help", "know", "give",
                    "kya", "hai", "tha", "thi", "the", "mein", "ko", "ki", "ka", "ke", "se",
                    "aur", "ye", "yeh", "wo", "woh", "batao", "suno", "nahi", "karo", "karna",
                    "bhi", "toh", "ab", "kuch", "baat", "chalo", "kyu", "kyun", "kaun", "kahan",
                    "kab", "kaise", "theek", "haan", "mat", "dena", "do",
                    "main", "hum", "tum", "aap", "hoon", "ho", "raha", "rahi", "rahe",
                    "de", "diya", "le", "liya", "kar", "gaya", "gayi", "gaye", "hua", "hui", "hue",
                    "ruko", "dekho", "bhejo", "bolo", "chahiye", "sakte", "sakta", "sakti",
                    "usko", "usako", "isko", "isako", "tumko", "tumako", "mujhe", "hamein",
                    "mere", "tere", "apne", "bhai", "yaar", "yar"
                }
                tokens_in_clean = set(re.findall(r"\b[a-zA-Z]{1,12}\b", clean.lower()))
                if not (tokens_in_clean & sentence_words):
                    return ""

        return clean

    def _build_stt_prompt(self) -> str:
        """Lightweight vocabulary hints for STT without conversational sentences to prevent prompt leakage."""
        return "Cruz Scribe, AskCruz, meeting notes, action items, Hindi, English, Hinglish."

    def _transcribe_with_deepgram(self, pcm_bytes: bytes) -> tuple:
        """Transcribe speech using Deepgram Nova-2 with zero prompt leakage and ~200ms latency.
        Returns: (transcript_text: str, success: bool)
        """
        try:
            api_key = self.deepgram_key or os.getenv("DEEPGRAM_API_KEY")
            if not api_key:
                return "", False

            wav_io = io.BytesIO()
            with wave.open(wav_io, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(pcm_bytes)
            wav_bytes = wav_io.getvalue()

            dg_model = os.getenv("DEEPGRAM_MODEL", "nova-3")
            # Natively boost the bot's wake words, key domain terms, and dynamically boost all currently present meeting participants.
            # All keywords are strictly percent-encoded with urllib.parse.quote to guarantee zero URL control character errors.
            raw_keywords = ["Cruz", "Hey Cruz", "Cruz Scribe", "AskCruz", "CEO"]
            if self.participants_provider:
                try:
                    parts = self.participants_provider()
                    if parts:
                        for p in parts[:12]:
                            clean_p = p.strip()
                            if clean_p and len(clean_p) >= 3:
                                raw_keywords.append(clean_p)
                                first_name = clean_p.split()[0]
                                if len(first_name) >= 3 and first_name != clean_p:
                                    raw_keywords.append(first_name)
                except Exception:
                    pass

            if dg_model.startswith("nova-3"):
                # Nova-3 takes plain keyterms (no weight) to boost names
                kw_str = "&".join([f"keyterm={urllib.parse.quote(k)}" for k in raw_keywords if k.strip()])
            else:
                dynamic_keywords = [f"{urllib.parse.quote(k)}:5" for k in raw_keywords if k.strip()]
                kw_str = "&".join([f"keywords={kw}" for kw in dynamic_keywords])
            url = (
                f"https://api.deepgram.com/v1/listen?model={dg_model}"
                f"&smart_format=true&punctuate=true"
                f"&{kw_str}"
            )
            # "multi" on Nova-3 handles English and Hindi mixed within one sentence. Hints bias it (they do not restrict it).
            # A second call in monolingual Hindi runs in parallel; it is used only when multi returns a foreign script.
            dg_lang = os.getenv("DEEPGRAM_LANGUAGE", "multi").strip().lower()
            if dg_lang in ("auto", "detect", "multi", ""):
                if dg_model.startswith("nova-3"):
                    lang_queries = [
                        "&language=multi&language_hint=hi&language_hint=en",
                        "&language=hi",
                    ]
                else:
                    lang_queries = ["&detect_language=true"]
            else:
                lang_queries = [f"&language={dg_lang}"]

            q_backlog = self.transcribe_queue.qsize()
            if q_backlog >= 6 and len(lang_queries) > 1:
                lang_queries = lang_queries[:1]
            timeout_sec = 3.0 if q_backlog >= 3 else float(os.getenv("DEEPGRAM_TIMEOUT_SEC", "6.5"))
            max_dg_tries = 1 if q_backlog >= 3 else 2

            def _has_foreign_script(s: str) -> bool:
                # Same rule as the language/script filter: only Latin and Devanagari are allowed.
                return any(ord(ch) > 127 and not ("ऀ" <= ch <= "ॿ") and ch not in "‘’“”–—…" for ch in s)

            def _dg_call(query: str) -> dict:
                last_err = None
                for dg_try in range(max_dg_tries):
                    try:
                        req = urllib.request.Request(
                            url + query,
                            data=wav_bytes,
                            headers={
                                "Authorization": f"Token {api_key.strip()}",
                                "Content-Type": "audio/wav"
                            },
                            method="POST"
                        )
                        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                            if resp.status != 200:
                                return {"text": "", "conf": None, "detected": ""}
                            payload = json.loads(resp.read().decode("utf-8"))
                        break
                    except Exception as dg_err:
                        last_err = dg_err
                        if dg_try == 0 and any(k in str(dg_err).lower() for k in ("timed out", "handshake", "reset", "eof", "temporarily")):
                            continue
                        raise
                else:
                    if last_err:
                        raise last_err
                channels = payload.get("results", {}).get("channels", [])
                alts = channels[0].get("alternatives", []) if channels else []
                if not alts:
                    return {"text": "", "conf": None, "detected": ""}
                transcript = alts[0].get("transcript", "").strip()
                # Deepgram docs name the detected-language field "languages" (a list); nova-3 multi may also populate per-word "language".
                detected_list = channels[0].get("languages") or payload.get("results", {}).get("languages") or []
                if not detected_list:
                    detected_list = list(dict.fromkeys(
                        w.get("language") for w in (alts[0].get("words") or []) if w.get("language")
                    ))
                detected = ",".join(str(x) for x in detected_list) if isinstance(detected_list, list) else str(detected_list)
                return {"text": transcript, "conf": alts[0].get("confidence"), "detected": detected}

            # Run all queries at the same time. Keep each result, or the exception it raised.
            outcomes = {}
            if len(lang_queries) > 1:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=len(lang_queries)) as ex:
                    futs = {q: ex.submit(_dg_call, q) for q in lang_queries}
                    for q, f in futs.items():
                        try:
                            outcomes[q] = f.result()
                        except Exception as e:
                            outcomes[q] = e
            else:
                try:
                    outcomes[lang_queries[0]] = _dg_call(lang_queries[0])
                except Exception as e:
                    outcomes[lang_queries[0]] = e

            # Choose the result. Multi is used unless it returned a foreign script, then the Hindi result is used if it is clean.
            primary_q = lang_queries[0]
            primary = outcomes.get(primary_q)
            hi_q = lang_queries[1] if len(lang_queries) > 1 else None
            def _is_foreign_detected(det: str) -> bool:
                if not det:
                    return False
                langs = [x.strip().lower().split("-")[0] for x in det.split(",") if x.strip()]
                return bool(langs) and all(l not in ("en", "hi") for l in langs)

            chosen, chosen_q = None, primary_q
            primary_foreign = isinstance(primary, dict) and primary["text"] and (
                _has_foreign_script(primary["text"]) or _is_foreign_detected(primary.get("detected", ""))
            )
            if isinstance(primary, dict) and primary["text"] and not primary_foreign:
                chosen = primary
            elif isinstance(primary, dict) and primary["text"]:
                hi_res = outcomes.get(hi_q) if hi_q else None
                if isinstance(hi_res, dict) and hi_res["text"] and not _has_foreign_script(hi_res["text"]):
                    chosen, chosen_q = hi_res, hi_q
                    logger.info(f"[STT Deepgram] multi returned foreign '{primary['text']}' [{primary.get('detected', '')}]; using Hindi-mode result '{hi_res['text']}'")
                else:
                    logger.info(f"[STT Deepgram] multi returned foreign '{primary['text']}' [{primary.get('detected', '')}] and hi-mode was empty; dropping.")
                    return "", True
            elif isinstance(primary, Exception) and hi_q:
                hi_res = outcomes.get(hi_q)
                if isinstance(hi_res, dict) and hi_res["text"]:
                    chosen, chosen_q = hi_res, hi_q
                    logger.info("[STT Deepgram] multi call failed; using Hindi-mode result.")

            if chosen is None:
                errs = [v for v in outcomes.values() if isinstance(v, Exception)]
                if errs and len(errs) == len(outcomes):
                    raise errs[0]
                # 200 OK with no speech (clean silence/ambient pause), or only one call failed
                return "", True

            detected = chosen["detected"]
            lang_tag = f" [{detected}]" if detected else ""
            mode_tag = " hi-mode" if chosen_q != primary_q else ""
            logger.info(f"[STT Deepgram {dg_model}{mode_tag}{lang_tag}] Transcribed ({len(chosen['text'])} chars): '{chosen['text']}'")
            _dg_tls.confidence = chosen["conf"]
            return chosen["text"], True
        except Exception as e:
            err_str = str(e).lower()
            if "401" in err_str or "403" in err_str:
                self._deepgram_cooldown_until = time.time() + 300.0
                logger.warning(f"[STT Dispatcher] Deepgram auth error: {e}. Cooldown set.")
            elif "429" in err_str:
                self._deepgram_cooldown_until = time.time() + 30.0
                logger.warning(f"[STT Dispatcher] Deepgram 429 caught: {e}. Cooldown set.")
            else:
                logger.warning(f"[STT Dispatcher] Deepgram note: {e}")
            return "", False

    def _get_groq_stt(self):
        """One shared Groq connection for speech-to-text, instead of a new one per audio chunk."""
        with self._groq_lock:
            if getattr(self, "_groq_stt_client", None) is None:
                from groq import Groq
                api_key = os.getenv("GROQ_API_KEY")
                # max_retries=0 prevents Groq SDK from sleeping for 3s on 429
                self._groq_stt_client = Groq(api_key=api_key, max_retries=0) if api_key else Groq(max_retries=0)
            return self._groq_stt_client

    def _transcribe_with_groq(self, pcm_bytes: bytes) -> str:
        """Transcribe speech using Groq Whisper-large-v3-turbo with context prompt and zero-sleep failover."""
        try:
            gc = self._get_groq_stt()

            wav_io = io.BytesIO()
            with wave.open(wav_io, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(pcm_bytes)
            wav_bytes = wav_io.getvalue()

            bio = io.BytesIO(wav_bytes)
            bio.name = "audio.wav"

            # Use whisper-large-v3-turbo for 2x speed and high-accuracy Hinglish context prompt
            model_name = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")
            stt_kwargs = {
                "model": model_name,
                "file": bio,
                "prompt": self._build_stt_prompt(),
                "temperature": 0.0,
                "response_format": "text",
            }
            # Hindi by default: without a language Whisper often writes English guesses for Hindi speech.
            env_lang = os.getenv("GROQ_STT_LANGUAGE", "hi")
            if env_lang:
                stt_kwargs["language"] = env_lang

            res = gc.audio.transcriptions.create(**stt_kwargs)
            out = res.strip() if isinstance(res, str) else (res.text.strip() if hasattr(res, "text") and isinstance(getattr(res, "text", None), str) else str(res).strip())
            if out:
                logger.info(f"[STT Groq Whisper Turbo] Transcribed ({len(out)} chars): '{out}'")
            return out
        except Exception as e:
            err_str = str(e).lower()
            if "429" in err_str or "rate limit" in err_str:
                self._groq_cooldown_until = time.time() + 12.0
                logger.warning(f"[STT Dispatcher] Groq 429 Rate Limit caught (non-blocking). Diverting to Gemini for 12s.")
            else:
                logger.warning(f"[STT Dispatcher] Groq transcription notice: {e}")
            return ""

    def _transcribe_with_gemini(self, pcm_bytes: bytes) -> str:
        """High-speed cloud failover transcription via Gemini Flash."""
        try:
            api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
            if not api_key:
                return ""
            from google.genai import types

            client = self.gemini_client
            if not client:
                from google import genai
                client = genai.Client(api_key=api_key)
            wav_io = io.BytesIO()
            with wave.open(wav_io, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(pcm_bytes)
            wav_bytes = wav_io.getvalue()

            sys_inst = (
                "Transcribe this meeting audio verbatim in English or Hinglish (Roman script). "
                "Output ONLY spoken words. If audio has only silence, noise, or breathing, return an empty string. "
                "CRITICAL: NEVER output timestamps, subtitle arrows (-->), or SRT line numbers."
            )

            resp = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                    sys_inst,
                ],
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    max_output_tokens=120,
                ),
            )
            out = (resp.text or "").strip()
            if (out.startswith('"') and out.endswith('"')) or (out.startswith("'") and out.endswith("'")):
                out = out[1:-1].strip()
            if out:
                logger.info(f"[STT Gemini Failover] Transcribed ({len(out)} chars): '{out}'")
            return out
        except Exception as e:
            logger.debug(f"[STT Gemini Failover] Gemini error: {e}")
            return ""

    def _transcribe_worker(self):
        while True:
            try:
                pcm_bytes, is_local, start_ts, onset_epoch, locked_speaker = self.transcribe_queue.get(timeout=0.2)
            except queue.Empty:
                # Exit only after capture has stopped (and flushed) and every queued chunk has been taken.
                if self._capture_done.is_set() and self.transcribe_queue.empty():
                    return
                continue

            try:
                # Dynamic Volume Conditioning: Boost quiet human speech & scale down loud shouting safely
                if pcm_bytes:
                    arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
                    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
                    rms = float(np.sqrt(np.mean(arr ** 2))) if arr.size else 0.0

                    # Reject any residual ambient hiss before hitting Whisper
                    if peak < 500.0 or rms < 160.0:
                        continue

                    if rms >= 180.0 and peak < 14000.0:
                        # Genuine quiet speech / whisper: boost up to 2.8x
                        boost_factor = min(2.8, 18000.0 / max(peak, 1.0))
                        arr = np.clip(arr * boost_factor, -32767, 32767)
                        pcm_bytes = arr.astype(np.int16).tobytes()
                    elif peak > 30000.0:
                        # Very loud / shouting: gently scale down to eliminate square-wave distortion
                        arr = np.clip(arr * (26000.0 / peak), -32767, 32767)
                        pcm_bytes = arr.astype(np.int16).tobytes()

                wav_io = io.BytesIO()
                with wave.open(wav_io, "wb") as wav_file:
                    wav_file.setnchannels(1)
                    wav_file.setsampwidth(2)
                    wav_file.setframerate(SAMPLE_RATE)
                    wav_file.writeframes(pcm_bytes)
                wav_bytes = wav_io.getvalue()

                text = ""
                handled_by_deepgram = False
                dg_conf = None

                # 1. PRIMARY: Deepgram (model set by DEEPGRAM_MODEL, default Nova-3; real-time meeting STT, zero 429)
                if self.deepgram_key and time.time() >= getattr(self, "_deepgram_cooldown_until", 0.0):
                    _dg_tls.confidence = None
                    text, handled_by_deepgram = self._transcribe_with_deepgram(pcm_bytes)
                    dg_conf = getattr(_dg_tls, "confidence", None)

                # 2. FALLBACK 1: Fast Groq whisper-large-v3-turbo (ONLY if Deepgram had network/auth error or is offline)
                if not handled_by_deepgram and time.time() >= getattr(self, "_groq_cooldown_until", 0.0) and self.groq_rate_limiter.try_acquire():
                    text = self._transcribe_with_groq(pcm_bytes)

                # 3. FALLBACK 2: Gemini STT (if Groq throttled or failed) with strict 15 RPM protection
                if not text and not handled_by_deepgram and self.gemini_client and time.time() >= getattr(self, "_gemini_cooldown_until", 0.0) and self.gemini_rate_limiter.try_acquire():
                    try:
                        text = self._transcribe_with_gemini(pcm_bytes)
                    except Exception as e:
                        err_s = str(e)
                        if "429" in err_s or "RESOURCE_EXHAUSTED" in err_s:
                            self._gemini_cooldown_until = time.time() + 300.0
                            logger.info("Gemini STT quota exhausted; switching to local STT.")
                        else:
                            logger.debug(f"Gemini STT note: {e}")

                # 4. Offline faster-whisper transcribe (ONLY if explicitly enabled via ENABLE_LOCAL_WHISPER to avoid freezing live meeting pipeline)
                if not text and os.getenv("ENABLE_LOCAL_WHISPER", "false").lower() == "true":
                    text = self._transcribe_with_whisper(pcm_bytes)

                # Very short lines are often noise. Keep them only when Deepgram is confident.
                # Hindi short replies often score lower; wake-word callouts ("Cruz", "Hey Cruz") must rarely be dropped.
                is_wake_short = bool(re.search(r"\b(?:cruz|cruze|kruz|cruise|krush|scribe)\b", text, re.IGNORECASE))
                if is_wake_short:
                    short_min = 0.25
                else:
                    short_min = 0.4 if re.search(r"[ऀ-ॿ]", text) else DEEPGRAM_SHORT_MIN_CONF
                if handled_by_deepgram and dg_conf is not None and len(text.split()) <= 2 and dg_conf < short_min:
                    logger.info(f"Dropped low-confidence short line ({dg_conf:.2f}): '{text}'")
                    continue
                clean = self._clean_transcript_text(text)
                if not clean:
                    if text.strip():  # silence (empty text) is not a drop worth logging
                        logger.info(f"Dropped by text filter: '{text}'")
                    continue

                # Filter low-energy Whisper silence hallucinations (e.g. ambient hiss decoded as standalone 'Thank you' or 'I'm sorry')
                c_test = clean.lower().strip(" .,?!'\"")
                if c_test in ("thank you", "thanks", "thank you very much", "i'm sorry", "sorry", "beeping", "bang", "good night, everybody") and rms < 450.0:
                    logger.info(f"Dropped low-energy silence hallucination: '{clean}' (rms={rms:.1f})")
                    continue

                if is_local:
                    speaker = "Room Mic"
                    with self._mic_lock:
                        # Echo = the mic line repeats remote speech IN ORDER. Compare runs of 3 consecutive words
                        # (not single words), so common Hindi words like "main" or "toh" cannot match a real sentence.
                        def _norm_tokens(t):
                            return [w.strip(".,?!'\"").lower() for w in t.split() if w.strip(".,?!'\"")]
                        mic_tok = _norm_tokens(clean)
                        mic_tris = {tuple(mic_tok[i:i + 3]) for i in range(len(mic_tok) - 2)}
                        lb_tris = set()
                        lb_norm_texts = []
                        for lb_ep, lb_txt in list(self._recent_lb_texts):
                            if abs(onset_epoch - lb_ep) < 20.0:
                                lb_tok = _norm_tokens(lb_txt)
                                lb_tris |= {tuple(lb_tok[i:i + 3]) for i in range(len(lb_tok) - 2)}
                                lb_norm_texts.append(" ".join(lb_tok))
                        if mic_tris:
                            # Bleed = at least 80% of the mic line's 3-word runs also occur in remote speech.
                            is_bleed = len(mic_tris & lb_tris) / len(mic_tris) >= 0.8
                        else:
                            # Very short mic line (under 3 words): bleed only if it appears word-for-word in remote speech.
                            mic_norm = " ".join(mic_tok)
                            is_bleed = bool(mic_norm) and any(mic_norm in t for t in lb_norm_texts)
                        if is_bleed:
                            has_wake = bool(re.search(r"\b(?:cruz|kruz|cruise)\b", clean, re.IGNORECASE))
                            lb_has_wake = any(re.search(r"\b(?:cruz|kruz|cruise)\b", t, re.IGNORECASE) for t in lb_norm_texts)
                            if has_wake and not lb_has_wake:
                                logger.info(f"Kept Room Mic line because it captured wake word missed by Loopback: '{clean}'")
                            else:
                                logger.info(f"Discarded Room Mic acoustic bleed of remote attendee speech: '{clean}'")
                                continue
                        self._recent_mic_texts.append((onset_epoch, clean.lower()))
                else:
                    with self._mic_lock:
                        self._recent_lb_texts.append((onset_epoch, clean.lower()))
                    if self._is_loopback_echo(onset_epoch, clean):
                        logger.info(f"Discarded loopback echo of host mic speech: '{clean}'")
                        continue

                    participants_list = self.participants_provider() if self.participants_provider else []
                    if locked_speaker and not any(x in locked_speaker.lower() for x in ["cruz scribe", "you"]):
                        speaker = locked_speaker
                    else:
                        live_now = self._safe_resolve_speaker(onset_epoch) or self._safe_resolve_speaker()
                        if live_now:
                            speaker = live_now
                        else:
                            remote_active = [p for p in participants_list if not any(x in p.lower() for x in ["cruz scribe", "you"])]
                            speaker = remote_active[0] if len(remote_active) == 1 else "Attendee"

                logger.info(f"[timing] speech to transcript: {time.time() - onset_epoch:.2f}s")
                ts = start_ts or time.strftime("%H:%M:%S")
                rel_sec = max(0.0, onset_epoch - self._meeting_start_epoch)
                logger.info(f"[{speaker} - {ts}]: {clean}")

                if self.on_transcript_callback:
                    self.on_transcript_callback({
                        "speaker": speaker,
                        "text": clean,
                        "timestamp": ts,
                        "start_sec": rel_sec,
                        "onset_epoch": onset_epoch,
                        "is_local": is_local
                    })
            except Exception as item_err:
                logger.error(f"[STT Worker Item Error]: {item_err}", exc_info=True)
