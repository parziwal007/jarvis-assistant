"""Talking over Jarvis (barge-in): it stops for the user, but not for its own voice from the speakers."""
import queue
import sys
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from brain import agent
from ears import barge_in
from mouth import speaker
from ui import webview_ui


def tone(level, samples=1600):
    """A 0.1 s int16 block whose RMS is about `level`."""
    wave = np.sin(np.linspace(0, 60 * np.pi, samples)) * level * np.sqrt(2)
    return np.clip(wave, -32767, 32767).astype(np.int16).tobytes()


def load_listener():
    """Imports ears.listener with a fake Whisper (the real one is a large download)."""
    if "ears.listener" in sys.modules:
        return sys.modules["ears.listener"]
    fake = types.ModuleType("faster_whisper")
    fake.WhisperModel = MagicMock()
    with patch.dict(sys.modules, {"faster_whisper": fake}):
        from ears import listener
    return listener


def wait_until(check, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


class EchoGateTests(unittest.TestCase):
    def setUp(self):
        barge_in.EchoGate.learned_coupling = None

    def tearDown(self):
        barge_in.EchoGate.learned_coupling = None

    def run_gate(self, gate, mic_levels, playing=0.1, base=200.0):
        level = {"value": playing}
        gate.playback_level = lambda: level["value"]
        return [m > gate.floor(m, base) for m in mic_levels]

    def test_never_triggers_on_the_first_moments_of_the_first_reply(self):
        gate = barge_in.EchoGate(margin=3.0)
        self.assertEqual(self.run_gate(gate, [5000] * 4), [False] * 4)

    def test_own_echo_stays_under_the_bar_but_the_user_does_not(self):
        gate = barge_in.EchoGate(margin=3.0)
        echo = 0.1 * 6000  # speakers reach the mic at 600 RMS while Jarvis plays at 0.1
        self.assertFalse(any(self.run_gate(gate, [echo] * 30)))
        louder_echo = [echo * 1.4, echo * 0.7, echo * 1.2] * 5  # normal ups and downs of speech
        self.assertFalse(any(self.run_gate(gate, louder_echo)))
        self.assertTrue(all(self.run_gate(gate, [echo * 6] * 3)))

    def test_learned_echo_is_kept_for_the_next_reply(self):
        gate = barge_in.EchoGate(margin=3.0)
        self.run_gate(gate, [600] * 10)
        fresh = barge_in.EchoGate(margin=3.0)
        self.assertTrue(self.run_gate(fresh, [600 * 6])[0])  # no warm-up needed any more
        self.assertFalse(self.run_gate(fresh, [600])[0])

    def test_with_headphones_normal_speech_triggers(self):
        gate = barge_in.EchoGate(margin=3.0)
        self.run_gate(gate, [40] * 10)  # nothing comes back from the speakers
        self.assertTrue(all(self.run_gate(gate, [1500] * 3)))

    def test_silence_before_the_voice_starts_uses_the_normal_bar(self):
        gate = barge_in.EchoGate(margin=3.0)
        self.assertEqual(self.run_gate(gate, [250, 400], playing=0.0, base=200.0), [False, True])

    def test_a_false_alarm_makes_it_harder_to_trigger(self):
        gate = barge_in.EchoGate(margin=3.0)
        self.run_gate(gate, [600] * 10)
        self.assertTrue(self.run_gate(gate, [600 * 4])[0])
        gate.false_alarm()
        self.assertFalse(self.run_gate(gate, [600 * 4])[0])

    def test_can_be_switched_off(self):
        with patch.dict("os.environ", {"JARVIS_BARGE_IN": "off"}):
            self.assertFalse(barge_in.enabled())
        with patch.dict("os.environ", {"JARVIS_BARGE_IN": ""}):
            self.assertTrue(barge_in.enabled())


class EchoTextTests(unittest.TestCase):
    spoken = "The weather in Delhi is sunny and 24 degrees, with a light breeze this evening."

    def test_jarvis_own_sentence_heard_back_is_echo(self):
        self.assertTrue(barge_in.looks_like_echo("the weather in delhi is sunny", self.spoken))
        self.assertTrue(barge_in.looks_like_echo("Sunny and 24 degrees with a light", self.spoken))

    def test_the_user_is_not_echo(self):
        self.assertFalse(barge_in.looks_like_echo("stop", self.spoken))
        self.assertFalse(barge_in.looks_like_echo("no wait open spotify", self.spoken))
        self.assertFalse(barge_in.looks_like_echo("what about tomorrow in delhi", self.spoken))


class SegmenterOnsetTests(unittest.TestCase):
    def test_needs_several_loud_blocks_in_a_row_while_jarvis_talks(self):
        listener = load_listener()
        segmenter = listener.UtteranceSegmenter(noise_level=100)
        segmenter.feed(tone(3000), floor=1000, onset_blocks=3, learn_noise=False)
        segmenter.feed(tone(100), floor=1000, onset_blocks=3, learn_noise=False)
        segmenter.feed(tone(3000), floor=1000, onset_blocks=3, learn_noise=False)
        self.assertFalse(segmenter.in_speech)
        segmenter.feed(tone(3000), floor=1000, onset_blocks=3, learn_noise=False)
        segmenter.feed(tone(3000), floor=1000, onset_blocks=3, learn_noise=False)
        self.assertTrue(segmenter.in_speech)

    def test_jarvis_voice_is_not_learned_as_background_noise(self):
        listener = load_listener()
        segmenter = listener.UtteranceSegmenter(noise_level=100)
        for _ in range(20):
            segmenter.feed(tone(900), floor=5000, onset_blocks=3, learn_noise=False)
        self.assertAlmostEqual(segmenter.noise, 100)


class _EndOfTest(Exception):
    pass


class FakeMicQueue(queue.Queue):
    """Hands out the test's blocks, then ends listen() so its thread doesn't linger into the next test."""

    def get(self, block=True, timeout=None):
        try:
            return super().get(block=False)
        except queue.Empty:
            raise _EndOfTest() from None


class ListenLoopTests(unittest.TestCase):
    """Runs the real listen() loop on fake microphone blocks while Jarvis is 'speaking'."""

    def setUp(self):
        self.listener = load_listener()
        barge_in.EchoGate.learned_coupling = 6000.0  # an already calibrated laptop
        self.events = []
        self.addCleanup(setattr, barge_in.EchoGate, "learned_coupling", None)
        self.addCleanup(self.listener.set_barge_in, None)
        self.listener.set_barge_in(self.events.append, playback_level=lambda: 0.1,
                                   spoken_text=lambda: "Here is a long essay about the history of the sun and stars.")
        self.listener.IS_JARVIS_AWAKE = True
        self.listener.AWAKE_UNTIL = time.time() + 60
        self.addCleanup(setattr, self.listener, "IS_JARVIS_AWAKE", False)

    def run_listen(self, blocks, transcript):
        listener = self.listener
        fake_queue = FakeMicQueue()
        for block in blocks:
            fake_queue.put(block)
        result = {}

        def run():
            try:
                result["value"] = listener.listen()
            except _EndOfTest:
                result["value"] = None

        with patch.object(listener, "audio_queue", fake_queue), \
                patch.object(listener, "_drain_audio", lambda: None), \
                patch.object(listener.engine, "transcribe", return_value=transcript), \
                patch.object(listener, "_noise_level", 100.0):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            worker.join(3)
        return result.get("value")

    def speaking(self, levels):
        return [(tone(level), True) for level in levels]

    def test_talking_over_jarvis_ducks_then_stops_it_and_returns_the_command(self):
        echo = 600
        blocks = self.speaking([echo] * 5 + [6000] * 8 + [echo] * 12)
        command = self.run_listen(blocks, "No wait, open Spotify.")
        self.assertEqual(command, "no wait open spotify")
        self.assertEqual(self.events, ["start", "confirm"])

    def test_own_voice_coming_back_is_ignored(self):
        blocks = self.speaking([600] * 5 + [6000] * 8 + [600] * 12)
        command = self.run_listen(blocks, "a long essay about the history of the sun")
        self.assertIsNone(command)  # nothing returned: still listening
        self.assertEqual(self.events, ["start", "cancel"])

    def test_echo_at_normal_loudness_never_even_ducks(self):
        blocks = self.speaking([600, 800, 500, 900, 700] * 6)
        self.assertIsNone(self.run_listen(blocks, "should not be transcribed"))
        self.assertEqual(self.events, [])

    def test_without_a_handler_the_microphone_is_muted_as_before(self):
        self.listener.set_barge_in(None)
        self.listener._muted.set()
        self.addCleanup(self.listener._muted.clear)
        captured = queue.Queue()
        with patch.object(self.listener, "audio_queue", captured):
            self.listener.audio_callback(tone(5000), 1600, None, None)
        self.assertIsNone(captured.get_nowait())


class SpeakerDuckingTests(unittest.TestCase):
    def tearDown(self):
        speaker.unduck()
        speaker._stop_requested.clear()

    def play(self, audio):
        outputs, levels = [], []

        class FakeStream:
            def __init__(self, callback, finished_callback, **_):
                self.callback, self.finished = callback, finished_callback

            def __enter__(self):
                frames = speaker.BLOCK_FRAMES
                while True:
                    out = np.zeros((frames, 1), dtype=np.float32)
                    try:
                        self.callback(out, frames, None, None)
                    except speaker.sd.CallbackStop:
                        outputs.append(out)
                        break
                    outputs.append(out)
                    levels.append(speaker.playback_level())
                self.finished()
                return self

            def __exit__(self, *exc):
                return False

        with patch.object(speaker.sd, "OutputStream", FakeStream):
            speaker._output(audio, 24000)
        return outputs, levels

    def test_ducking_lowers_the_voice_and_reports_the_level(self):
        audio = np.full(speaker.BLOCK_FRAMES * 3, 0.5, dtype=np.float32)
        outputs, levels = self.play(audio)
        self.assertAlmostEqual(float(outputs[0].max()), 0.5)
        self.assertAlmostEqual(levels[0], 0.5, places=3)
        speaker.duck(0.25)
        outputs, levels = self.play(audio)
        self.assertAlmostEqual(float(outputs[0].max()), 0.125)
        self.assertAlmostEqual(levels[0], 0.125, places=3)
        self.assertEqual(speaker.playback_level(), 0.0)  # quiet again after playing

    def test_each_reply_starts_at_full_volume_and_knows_its_text(self):
        seen = {}

        def fake_speak(text):
            seen["volume"], seen["text"] = speaker._volume, speaker.current_text()

        speaker.duck(0.1)
        with patch.object(speaker, "_speak", fake_speak):
            speaker.speak("Hello  there.")
        self.assertEqual(seen, {"volume": 1.0, "text": "Hello there."})
        self.assertEqual(speaker.current_text(), "")


class FakeSpeaker:
    """Stands in for mouth.speaker: speak() blocks until stop()."""

    def __init__(self):
        self.stopped = threading.Event()
        self.started = threading.Event()
        self.said, self.ducks = [], []

    def __call__(self, text):
        self.stopped.clear()
        self.said.append(text)
        self.started.set()
        self.stopped.wait(3)

    def stop(self):
        self.stopped.set()

    def duck(self, volume=0.25):
        self.ducks.append(volume)

    def unduck(self):
        self.ducks.append(1.0)


class InterruptTests(unittest.TestCase):
    def make_app(self, handle):
        voice = FakeSpeaker()
        app = webview_ui.JarvisApp(handle, listener=None, speak=voice)
        threading.Thread(target=app._command_loop, daemon=True).start()
        self.addCleanup(setattr, app, "running", False)
        return app, voice

    def test_typing_while_jarvis_talks_cuts_it_off_and_answers_the_new_request(self):
        app, voice = self.make_app(lambda text, source: (f"Answer to {text}", False))
        app.submit("tell me a long story")
        self.assertTrue(voice.started.wait(2))
        voice.started.clear()
        app.submit("what time is it")
        self.assertTrue(wait_until(lambda: voice.said[-1:] == ["Answer to what time is it"]))
        self.assertEqual(voice.said, ["Answer to tell me a long story", "Answer to what time is it"])

    def test_typing_while_jarvis_is_still_thinking_drops_the_old_answer(self):
        release = threading.Event()

        def handle(text, source):
            if text == "slow question":
                release.wait(3)
            return f"Answer to {text}", False

        app, voice = self.make_app(handle)
        app.submit("slow question")
        self.assertTrue(wait_until(lambda: app.busy == 1))
        app.submit("quick question")
        self.assertTrue(voice.started.wait(2))
        self.assertEqual(voice.said, ["Answer to quick question"])  # didn't wait behind the slow one
        voice.stop()
        release.set()
        time.sleep(0.2)
        self.assertEqual(voice.said, ["Answer to quick question"])  # the old answer is never spoken
        self.assertTrue(wait_until(lambda: app.busy == 0))

    def test_saying_stop_only_silences(self):
        app, voice = self.make_app(lambda text, source: ("A very long essay.", False))
        app.submit("write an essay")
        self.assertTrue(voice.started.wait(2))
        app._take_input("voice", "stop")
        self.assertTrue(voice.stopped.is_set())
        time.sleep(0.3)
        self.assertEqual(voice.said, ["A very long essay."])
        self.assertTrue(app.commands.empty())

    def test_barge_in_events_duck_restore_and_stop(self):
        app, voice = self.make_app(lambda text, source: ("A long reply.", False))
        app.submit("hello")
        self.assertTrue(voice.started.wait(2))
        app.on_barge_in("start")
        app.on_barge_in("cancel")
        self.assertEqual(voice.ducks, [0.25, 1.0])
        self.assertFalse(voice.stopped.is_set())
        app.on_barge_in("confirm")
        self.assertTrue(voice.stopped.is_set())

    def test_interrupted_steps_are_not_shown(self):
        app, _ = self.make_app(lambda text, source: ("", False))
        job = webview_ui.Job("typed", "x")
        job.thread = threading.current_thread()
        app.current_job = job
        app._on_step("open_app", {"name": "Spotify"}, "run")
        job.cancel.set()
        app._on_step("open_app", {"name": "Spotify"}, "ok")
        events = []
        while not app.events.empty():
            events.append(app.events.get_nowait())
        self.assertEqual([e for e in events if e[0] == "step"],
                         [["step", {"label": "Opening Spotify", "status": "run"}]])


class AgentCancelTests(unittest.TestCase):
    def tearDown(self):
        agent.set_cancel_event(None)

    def test_an_interrupted_request_runs_no_tools(self):
        cancel = threading.Event()
        agent.set_cancel_event(cancel)
        plan = '{"actions": [{"tool": "open_app", "args": {"name": "Spotify"}}], "reply": "Opening.", "done": true}'

        def slow_model(*args, **kwargs):
            cancel.set()  # the user typed something else while the model was planning
            return plan, True

        with patch.object(agent.llm, "complete", side_effect=slow_model), \
                patch.object(agent.llm, "offline_ai_available", return_value=False), \
                patch.object(agent.tools, "execute") as execute:
            self.assertEqual(agent.handle("open spotify", "typed"), "")
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
