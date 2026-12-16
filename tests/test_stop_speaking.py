"""A long reading (e.g. an essay) can be cut short by typing "stop" or clicking the orb."""
import threading
import time
import unittest
from unittest.mock import patch

from mouth import speaker
from ui import webview_ui


class StopSpeakingTests(unittest.TestCase):
    def tearDown(self):
        speaker._stop_requested.clear()

    def test_stop_cuts_a_long_reading_short(self):
        played = []
        started = threading.Event()

        def fake_play(path):
            if speaker._stop_requested.is_set():
                return
            played.append(path)
            started.set()
            time.sleep(0.2)

        with patch.object(speaker, "edge_tts", object()), \
                patch.object(speaker, "_synthesize", side_effect=lambda text, *a: text), \
                patch.object(speaker, "_play", side_effect=fake_play):
            essay = " ".join(f"This is sentence number {i} of a very long essay." for i in range(40))
            worker = threading.Thread(target=speaker.speak, args=(essay,))
            worker.start()
            self.assertTrue(started.wait(2))
            speaker.stop()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertLess(len(played), 3)

    def test_typed_stop_interrupts_speech_without_queueing(self):
        stops = []

        def speak(text):
            pass

        speak.stop = lambda: stops.append(True)
        app = webview_ui.JarvisApp(lambda text, source: ("", False), listener=None, speak=speak)
        app.state = "speaking"
        app.submit("Stop.")
        self.assertEqual(stops, [True])
        self.assertTrue(app.commands.empty())

    def test_stop_is_a_normal_command_when_not_speaking(self):
        app = webview_ui.JarvisApp(lambda text, source: ("", False), listener=None, speak=lambda text: None)
        app.state = "idle"
        app.submit("stop")
        self.assertEqual(app.commands.get_nowait(), ("typed", "stop"))

    def test_closing_the_window_silences_speech(self):
        stops = []

        def speak(text):
            pass

        speak.stop = lambda: stops.append(True)
        app = webview_ui.JarvisApp(lambda text, source: ("", False), listener=None, speak=speak)
        app.close(destroy=False)
        self.assertEqual(stops, [True])


if __name__ == "__main__":
    unittest.main()
