"""Jarvis should sound like a person: says what it's doing when work takes a while, doesn't read out
paths or markdown, and doesn't answer "Jarvis?" with the same words every time."""
import threading
import time
import unittest
from unittest.mock import patch

from brain import agent, persona
from mouth import speaker
from ui import webview_ui


def wait_until(check, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


class SpeakableTests(unittest.TestCase):
    def test_paths_are_said_as_just_the_file_name(self):
        text = r"Created your text file on the Desktop: C:\Users\sarth\OneDrive\Desktop\Sun_Essay.txt."
        self.assertEqual(speaker.speakable(text), "Created your text file on the Desktop: Sun_Essay.txt.")

    def test_links_are_said_as_the_site(self):
        self.assertEqual(speaker.speakable("See https://www.youtube.com/watch?v=abc123 now"), "See youtube.com now")

    def test_markdown_is_not_read_out(self):
        said = speaker.speakable("## Summary\n- **Apples** are red\n- Bananas are *yellow*\n1. Step one")
        self.assertNotIn("*", said)
        self.assertNotIn("#", said)
        self.assertEqual(" ".join(said.split()), "Summary Apples are red. Bananas are yellow. Step one.")

    def test_ordinary_text_is_left_alone(self):
        text = "It's 24 degrees in Delhi, and 2 * 3 is 6. snake_case stays."
        self.assertEqual(speaker.speakable(text), text)

    def test_speak_uses_the_spoken_version(self):
        said = []
        with patch.object(speaker, "_speak", side_effect=said.append):
            speaker.speak(r"Saved it to C:\Users\sarth\Documents\notes.txt.")
        self.assertEqual(said, ["Saved it to notes.txt."])


class WakeReplyTests(unittest.TestCase):
    def test_never_the_same_twice_in_a_row(self):
        replies = [persona.wake_reply("Sarthak") for _ in range(30)]
        self.assertTrue(all(a != b for a, b in zip(replies, replies[1:])))
        self.assertTrue(set(replies) <= set(persona.wake_replies("Sarthak")))

    def test_all_short_enough_to_be_cached(self):
        self.assertTrue(all(len(reply) <= speaker.CACHE_MAX_CHARS for reply in persona.wake_replies("Sarthak")))


class SpokenPromptTests(unittest.TestCase):
    def test_voice_requests_ask_for_short_spoken_replies(self):
        with patch.object(agent.tools, "describe_tools", return_value=""), \
                patch.object(agent.memory, "prompt_section", return_value=""):
            spoken, typed = agent._planner_prompt(spoken=True), agent._planner_prompt(spoken=False)
        self.assertIn("spoken aloud", spoken)
        self.assertNotIn("spoken aloud", typed)


class Voice:
    def __init__(self):
        self.said = []

    def __call__(self, text):
        self.said.append(text)
        time.sleep(0.05)

    def stop(self):
        pass


class AcknowledgementTests(unittest.TestCase):
    def setUp(self):
        self.voice = Voice()
        self.addCleanup(setattr, agent, "ack_listener", None)

    def run_command(self, work_seconds, final="Opened your mail. Two are urgent."):
        app = webview_ui.JarvisApp(None, listener=None, speak=self.voice)
        agent.ack_listener = app._on_ack

        def handle(text, source):
            agent._report_ack("Checking your mail.")
            time.sleep(work_seconds)
            return final, False

        app.handle_command = handle
        threading.Thread(target=app._command_loop, daemon=True).start()
        self.addCleanup(setattr, app, "running", False)
        app.submit("check my mail")
        self.assertTrue(wait_until(lambda: app.busy == 0 and app.commands_done == 1, 5))
        time.sleep(0.1)
        return app

    def test_slow_work_says_what_it_is_doing_first(self):
        with patch.object(webview_ui, "ACK_DELAY", 0.1):
            app = self.run_command(0.4)
        self.assertEqual(self.voice.said, ["Checking your mail.", "Opened your mail. Two are urgent."])
        replies = [p for kind, p in list(app.events.queue) if kind == "reply"]
        self.assertEqual(replies[0], {"text": "Checking your mail.", "interim": True})

    def test_quick_work_just_gives_the_result(self):
        with patch.object(webview_ui, "ACK_DELAY", 0.5):
            self.run_command(0.05)
        self.assertEqual(self.voice.said, ["Opened your mail. Two are urgent."])

    def test_does_not_say_the_same_thing_twice(self):
        with patch.object(webview_ui, "ACK_DELAY", 0.1):
            self.run_command(0.4, final="Checking your mail")
        self.assertEqual(self.voice.said, ["Checking your mail."])


if __name__ == "__main__":
    unittest.main()


class FillerTests(unittest.TestCase):
    def make_app(self, handle):
        voice = Voice()
        app = webview_ui.JarvisApp(handle, listener=None, speak=voice)
        threading.Thread(target=app._command_loop, daemon=True).start()
        self.addCleanup(setattr, app, "running", False)
        return app, voice

    def slow(self, seconds):
        def handle(text, source):
            time.sleep(seconds)
            return "It's sunny and 24 degrees.", False
        return handle

    def test_slow_spoken_answer_gets_a_one_sec_first(self):
        with patch.object(webview_ui, "FILLER_DELAY", 0.1):
            app, voice = self.make_app(self.slow(0.4))
            app._take_input("voice", "what's the weather")
            self.assertTrue(wait_until(lambda: len(voice.said) == 2))
        self.assertIn(voice.said[0], persona.FILLERS)
        self.assertEqual(voice.said[1], "It's sunny and 24 degrees.")

    def test_typed_or_quick_answers_get_no_filler(self):
        with patch.object(webview_ui, "FILLER_DELAY", 0.1):
            app, voice = self.make_app(self.slow(0.4))
            app.submit("what's the weather")
            self.assertTrue(wait_until(lambda: len(voice.said) == 1))
        self.assertEqual(voice.said, ["It's sunny and 24 degrees."])
        with patch.object(webview_ui, "FILLER_DELAY", 0.5):
            app2, voice2 = self.make_app(self.slow(0.05))
            app2._take_input("voice", "what's the weather")
            self.assertTrue(wait_until(lambda: len(voice2.said) == 1))
            time.sleep(0.6)
        self.assertEqual(voice2.said, ["It's sunny and 24 degrees."])

    def test_fillers_vary_and_are_cacheable(self):
        picks = [persona.filler() for _ in range(20)]
        self.assertTrue(all(a != b for a, b in zip(picks, picks[1:])))
        self.assertTrue(all(len(f) <= speaker.CACHE_MAX_CHARS for f in persona.FILLERS))


class SpeculativeTranscriptionTests(unittest.TestCase):
    def test_words_are_written_out_during_the_pause(self):
        from tests.test_barge_in import load_listener

        listener = load_listener()
        calls = []

        def transcribe(audio):
            calls.append(len(audio))
            return "open spotify"

        with patch.object(listener.engine, "transcribe", side_effect=transcribe):
            spec = listener.Speculation(b"abcd", voiced=5)
            # only silence came after it: the early result is used, no second Whisper run
            self.assertEqual(listener._transcribe(b"abcd\0\0", 5, spec), "open spotify")
            self.assertEqual(calls, [4])
            # the user kept talking: transcribe the whole thing again
            self.assertEqual(listener._transcribe(b"abcdefgh", 9, spec), "open spotify")
            self.assertEqual(calls, [4, 8])
