import asyncio
import os
import queue
import re
import threading
import subprocess
import sys
import tempfile
import time

import numpy as np
import sounddevice as sd
import soundfile as sf

try:
    import edge_tts
except ImportError:
    edge_tts = None


def sanitize_text(text):
    """Normalize whitespace before passing speech text to the synthesizer."""
    if not text:
        return ""
    text = text.replace("\n", " ").replace("\r", " ")
    return " ".join(text.split()).strip()


_PATH = re.compile(r"\b[A-Za-z]:\\(?:[^\\\s:*?\"<>|]+\\)*([^\\:*?\"<>|\r\n]+?)(?=[\s,;)]*(?:$|[\s,;)])|\.(?:\s|$))")
_URL = re.compile(r"https?://(?:www\.)?([^/\s]+)[^\s]*", re.IGNORECASE)
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")


def speakable(text):
    """Turns what Jarvis shows on screen into what sounds natural out loud.

    The window still shows the full text; the voice skips markdown symbols, says "Sun_Essay.txt" instead of
    a whole C:\\Users\\... path, and "youtube.com" instead of a long link.
    """
    if not text:
        return ""
    text = _URL.sub(lambda m: m.group(1), text)
    text = _PATH.sub(lambda m: m.group(1).strip(), text)
    text = _EMOJI.sub("", text)
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"(\*\*|__|`)", "", text)
    text = re.sub(r"(?m)^\s*#{1,6}\s*", "", text)
    # Bullets and numbered lines become sentences instead of being read as "dash" or run together.
    text = re.sub(r"(?m)^\s*(?:[-*\u2022]|\d+[.)])\s+(.*?)[.!?]?\s*$", r"\1.", text)
    text = re.sub(r"(?<![\w*])\*(\w[^*\n]*?)\*(?![\w*])", r"\1", text)  # *italic*
    return text


FALLBACK_VOICE = "en-US-GuyNeural"


def voice_settings():
    """Voice, speed and pitch from .env (JARVIS_NEURAL_VOICE, JARVIS_VOICE_RATE, JARVIS_VOICE_PITCH)."""
    voice = os.getenv("JARVIS_NEURAL_VOICE", "").strip() or "en-US-AvaMultilingualNeural"
    rate = os.getenv("JARVIS_VOICE_RATE", "").strip() or "+0%"
    pitch = os.getenv("JARVIS_VOICE_PITCH", "").strip() or "+0Hz"
    return voice, rate, pitch


async def _save_neural_speech(text, output_path, voice_name, rate, pitch):
    communicate = edge_tts.Communicate(text, voice_name, rate=rate, pitch=pitch)
    await communicate.save(output_path)


CACHE_MAX_CHARS = 90  # short, frequently repeated phrases ("Yes, Sarthak?", "Turning the volume up.")


def _cache_path(text, voice_name, rate, pitch):
    import hashlib

    base = os.getenv("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache")
    key = hashlib.sha1(f"{voice_name}|{rate}|{pitch}|{text}".encode("utf-8")).hexdigest()
    return os.path.join(base, "JarvisAssistant", "voice_cache", f"{key}.mp3")


def _synthesize(text, voice_name, rate, pitch):
    """Returns the path of a temporary mp3 with the spoken text (from the cache when possible)."""
    import shutil

    cache = _cache_path(text, voice_name, rate, pitch) if len(text) <= CACHE_MAX_CHARS else None
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as audio_file:
        audio_path = audio_file.name
    if cache and os.path.isfile(cache) and os.path.getsize(cache) > 0:
        shutil.copyfile(cache, audio_path)
        return audio_path
    path = _synthesize_online(text, audio_path, voice_name, rate, pitch)
    if cache:
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            shutil.copyfile(path, cache)
        except OSError:
            pass
    return path


def warm_cache(phrases):
    """Pre-generates phrases Jarvis says often, so they play instantly later. Safe to run in the background."""
    if edge_tts is None:
        return
    voice_name, rate, pitch = voice_settings()
    for phrase in phrases:
        try:
            _remove(_synthesize(sanitize_text(phrase), voice_name, rate, pitch))
        except Exception:
            pass


def _is_network_error(exc):
    return isinstance(exc, (OSError, TimeoutError, asyncio.TimeoutError)) or "connect" in type(exc).__name__.lower()


def _synthesize_online(text, audio_path, voice_name, rate, pitch):
    try:
        asyncio.run(asyncio.wait_for(_save_neural_speech(text, audio_path, voice_name, rate, pitch), timeout=30))
    except Exception as exc:
        if voice_name == FALLBACK_VOICE or _is_network_error(exc):  # another voice won't help offline
            _remove(audio_path)
            raise
        print(f"[Speech] Voice {voice_name} failed ({exc}); using {FALLBACK_VOICE}.")
        try:
            asyncio.run(asyncio.wait_for(_save_neural_speech(text, audio_path, FALLBACK_VOICE, rate, pitch), timeout=30))
        except Exception:
            _remove(audio_path)
            raise
    return audio_path


_stop_requested = threading.Event()
_sapi_process = None
# Read by the playing thread's own audio callback (plain floats: safe to set from any thread).
_volume = 1.0          # lowered while Jarvis checks whether the user is talking over it
_playback_level = 0.0  # RMS of what is playing right now, so the listener can tell Jarvis's echo from the user
_current_text = ""     # what Jarvis is saying, so the listener can spot its own words coming back


def duck(volume=0.25):
    """Lowers Jarvis's voice at once (the user may be talking over it). Undo with unduck()."""
    global _volume
    _volume = max(0.0, min(1.0, float(volume)))


def unduck():
    global _volume
    _volume = 1.0


def playback_level():
    """How loud Jarvis is playing right now (0.0 when silent)."""
    return _playback_level


def current_text():
    """The sentence(s) Jarvis is speaking right now, "" when quiet."""
    return _current_text


def stop():
    """Stops whatever Jarvis is saying right now (e.g. the user typed "stop" during a long essay)."""
    # Only set the flag here. Calling sounddevice from this (other) thread while the speech thread plays and
    # the microphone stream runs crashed Jarvis outright (heap corruption, 0xc0000374). The playing thread's
    # own audio callback sees the flag and goes silent within one audio block.
    _stop_requested.set()
    process = _sapi_process
    if process is not None and process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass


def _play(audio_path):
    try:
        if _stop_requested.is_set():
            return
        audio, sample_rate = sf.read(audio_path, dtype="float32")
        _output(audio, sample_rate)
    finally:
        _remove(audio_path)


BLOCK_FRAMES = 1024  # ~40 ms at 24 kHz: how quickly a stop is heard


def _output(audio, sample_rate):
    """Plays audio on this thread's own output stream and returns early, silently, once stop() is called."""
    if audio.ndim == 1:
        audio = audio.reshape(-1, 1)
    position = 0
    finished = threading.Event()

    def callback(outdata, frames, _time, _status):
        global _playback_level
        nonlocal position
        if _stop_requested.is_set():
            outdata.fill(0)
            _playback_level = 0.0
            raise sd.CallbackStop
        chunk = audio[position:position + frames]
        volume = _volume
        outdata[:len(chunk)] = chunk if volume >= 1.0 else chunk * volume
        _playback_level = float(np.sqrt(np.mean(np.square(chunk)))) * volume if len(chunk) else 0.0
        if len(chunk) < frames:
            outdata[len(chunk):] = 0
            raise sd.CallbackStop
        position += frames

    global _playback_level
    try:
        with sd.OutputStream(samplerate=sample_rate, channels=audio.shape[1], dtype="float32",
                             blocksize=BLOCK_FRAMES, callback=callback, finished_callback=finished.set):
            while not finished.wait(0.05):
                if _stop_requested.is_set():
                    break  # leaving the with-block closes the stream from this same thread
    finally:
        _playback_level = 0.0


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def split_sentences(text, min_chars=40, first_min_chars=12):
    """Splits text into speakable chunks; very short sentences are joined to the next one.

    The first chunk may be shorter (one sentence), because Jarvis can't start talking until it is
    synthesized: a short first piece means the voice starts sooner while the rest is prepared.
    """
    pieces = [piece.strip() for piece in re.split(r"(?<=[.!?])\s+", text) if piece.strip()]
    chunks, current = [], ""
    for piece in pieces:
        current = f"{current} {piece}".strip()
        if len(current) >= (min_chars if chunks else first_min_chars):
            chunks.append(current)
            current = ""
    if current:
        chunks.append(current)
    return chunks or [text]


def _speak_neural(text, voice_name=None, rate=None, pitch=None):
    """Speaks text, generating the next sentence while the current one plays (much less waiting)."""
    if edge_tts is None:
        raise RuntimeError("edge-tts is not installed")
    default_voice, default_rate, default_pitch = voice_settings()
    voice_name, rate, pitch = voice_name or default_voice, rate or default_rate, pitch or default_pitch

    chunks = split_sentences(text)
    first = _synthesize(chunks[0], voice_name, rate, pitch)  # errors here fall back to the offline voice
    if len(chunks) == 1:
        _play(first)
        return

    ready = queue.Queue(maxsize=2)

    def produce():
        for chunk in chunks[1:]:
            if _stop_requested.is_set():
                break
            try:
                ready.put(_synthesize(chunk, voice_name, rate, pitch))
            except Exception as exc:
                print(f"[Speech] Skipped part of the reply: {exc}")
                break
        ready.put(None)

    threading.Thread(target=produce, daemon=True).start()
    _play(first)
    while True:
        path = ready.get()
        if path is None:
            break
        _play(path)  # skips (and deletes) the rest once stop() was called


def _speak_windows(text):
    global _sapi_process
    command = (
        f'Add-Type -AssemblyName System.speech; '
        f'$text = [Console]::In.ReadToEnd(); '
        f'$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer; '
        f'$voiceName = $env:JARVIS_VOICE; '
        f'if (-not $voiceName) {{ $voiceName = "Microsoft David Desktop" }}; '
        f'try {{ $synth.SelectVoice($voiceName) }} catch {{ }}; '
        f'$synth.Rate = -1; '
        f'$synth.Volume = 100; '
        f'$synth.Speak($text)'
    )
    if _stop_requested.is_set():
        return
    process = subprocess.Popen(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _sapi_process = process
    try:
        _, error = process.communicate(text)
    finally:
        _sapi_process = None
    if process.returncode and not _stop_requested.is_set():
        raise RuntimeError((error or "").strip()[:300])


NEURAL_RETRY_SECONDS = 60
_neural_down_until = 0.0  # after the online voice fails, use the offline voice straight away for a while


def _is_cached(text):
    voice_name, rate, pitch = voice_settings()
    if len(text) > CACHE_MAX_CHARS or len(split_sentences(text)) != 1:
        return False
    cache = _cache_path(text, voice_name, rate, pitch)
    return os.path.isfile(cache) and os.path.getsize(cache) > 0


def speak(text):
    """Speak with an American neural voice, falling back to Windows SAPI offline.

    When the neural voice has just failed (usually no internet), skip it for NEURAL_RETRY_SECONDS so
    offline replies aren't delayed by another network timeout. Cached phrases still use the neural voice.
    """
    global _current_text
    _stop_requested.clear()
    unduck()
    clean_phrase = sanitize_text(speakable(text))
    if not clean_phrase:
        return
    _current_text = clean_phrase
    try:
        _speak(clean_phrase)
    finally:
        _current_text = ""
        unduck()


def _speak(clean_phrase):
    global _neural_down_until

    if time.monotonic() >= _neural_down_until or _is_cached(clean_phrase):
        try:
            _speak_neural(clean_phrase)
            _neural_down_until = 0.0
            return
        except KeyboardInterrupt:
            sys.exit(0)
        except Exception as exc:
            _neural_down_until = time.monotonic() + NEURAL_RETRY_SECONDS
            print(f"[Speech] Neural voice unavailable; using offline voice: {exc}")

    try:
        _speak_windows(clean_phrase)
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as exc:
        print(f"[Speech] Could not start Windows speech synthesis: {exc}")
