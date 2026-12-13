"""Barge-in: letting the user talk over Jarvis without Jarvis's own voice cutting itself off.

While Jarvis speaks, the microphone also hears Jarvis through the laptop speakers (the "echo"). Three
checks keep that echo from counting as the user:

1. Loudness against the echo. The speaker reports how loud it is playing right now; this gate learns how
   much of that reaches the microphone (the "coupling") and only treats sound as the user when it is
   clearly louder than the expected echo (ECHO_MARGIN times), and clearly above the room's noise.
2. Duration. The sound must stay that loud for ONSET_BLOCKS blocks in a row (0.3 s), so a loud word
   or a click in Jarvis's own speech doesn't trigger it.
3. Words. Jarvis only lowers its voice when 1 and 2 pass; it stops for good once Whisper has written the
   words out and they are not just Jarvis's own sentence heard back (looks_like_echo), and not noise.

Headphones remove the echo entirely, so barge-in is easiest there.

.env settings:
  JARVIS_BARGE_IN=off            mute the microphone while Jarvis speaks, as before
  JARVIS_BARGE_IN_MARGIN=3.0     how much louder than Jarvis's echo you must be (higher = harder to trigger)
"""
import os
import re

import numpy as np

BLOCK_SECONDS = 0.1
ONSET_BLOCKS = 3            # 0.3 s of sustained loud sound
LEARN_BLOCKS = 4            # the first 0.4 s of each reply only learns the echo, never triggers
REFERENCE_BLOCKS = 5        # playback level = loudest of the last 0.5 s (covers speaker/mic latency)
DEFAULT_COUPLING = 4000.0   # mic level (int16 RMS) per unit of playback RMS, before anything is learned
COUPLING_DECAY = 0.97       # the learned echo slowly relaxes (halves in ~2 s) so one spike doesn't stick
MIN_LEARN_REFERENCE = 0.01   # only learn the echo while Jarvis plays clearly audible sound
MIN_COUPLING = 1.0
NOISE_FACTOR = 1.5          # over the normal speech threshold while Jarvis talks
DUCK_VOLUME = 0.25          # Jarvis's volume while it checks whether you really spoke


def enabled():
    return os.getenv("JARVIS_BARGE_IN", "on").strip().lower() not in {"off", "0", "false", "no"}


def echo_margin():
    try:
        return max(1.2, float(os.getenv("JARVIS_BARGE_IN_MARGIN", "") or 3.0))
    except ValueError:
        return 3.0


def block_rms(block):
    samples = np.frombuffer(block, dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0


class EchoGate:
    """Decides, block by block, how loud the microphone must be to count as the user while Jarvis talks."""

    # Kept across replies so later replies start already calibrated to this room and these speakers.
    learned_coupling = None

    def __init__(self, playback_level=None, margin=None):
        self.playback_level = playback_level or (lambda: 0.0)
        self.margin = margin or echo_margin()
        self.coupling = EchoGate.learned_coupling or DEFAULT_COUPLING
        self.reset()

    def reset(self):
        """Call when Jarvis starts (or stops) speaking."""
        self.references = []
        self.playing_blocks = 0

    def _reference(self):
        try:
            level = float(self.playback_level() or 0.0)
        except Exception:
            level = 0.0
        self.references = (self.references + [max(0.0, level)])[-REFERENCE_BLOCKS:]
        return max(self.references)

    def floor(self, mic_rms, base_threshold, learning=True):
        """Returns the level the microphone must exceed to count as the user (float("inf") = never).

        learning=False while the user is talking, so their voice isn't learned as echo.
        """
        reference = self._reference()
        if reference > 1e-4:
            self.playing_blocks += 1
        calibrated = EchoGate.learned_coupling is not None
        settling = not calibrated and 0 < self.playing_blocks <= LEARN_BLOCKS
        level = max(base_threshold * NOISE_FACTOR, self.coupling * reference * self.margin)
        # Learn from blocks that are clearly Jarvis playing: everything during the first moments of the very
        # first reply, and after that only blocks quieter than the gate (anything louder might be the user).
        if learning and reference >= MIN_LEARN_REFERENCE and (settling or mic_rms < level):
            self.coupling = max(mic_rms / reference, self.coupling * COUPLING_DECAY, MIN_COUPLING)
            level = max(base_threshold * NOISE_FACTOR, self.coupling * reference * self.margin)
            if not settling:
                EchoGate.learned_coupling = self.coupling
        if settling:
            return float("inf")  # first reply ever: listen to the echo before trusting the gate
        return level

    def false_alarm(self):
        """The words turned out to be Jarvis's own voice: be harder to trigger from now on."""
        self.coupling *= 1.5
        EchoGate.learned_coupling = self.coupling


_WORD = re.compile(r"[a-z0-9']+")


def _words(text):
    return _WORD.findall((text or "").lower())


def looks_like_echo(heard, spoken):
    """True when what the microphone heard is mostly a piece of what Jarvis is saying.

    "the weather in delhi is sunny" heard while Jarvis says "The weather in Delhi is sunny and 24 degrees"
    is echo; "stop" or "no wait, open spotify" is the user.
    """
    heard_words, spoken_words = _words(heard), _words(spoken)
    if len(heard_words) < 2 or len(spoken_words) < 2:
        return False
    spoken_pairs = set(zip(spoken_words, spoken_words[1:]))
    heard_pairs = list(zip(heard_words, heard_words[1:]))
    matched = sum(1 for pair in heard_pairs if pair in spoken_pairs)
    return matched / len(heard_pairs) >= 0.5
