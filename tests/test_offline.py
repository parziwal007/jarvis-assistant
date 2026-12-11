import os
import time
import unittest
from unittest.mock import patch

from automation import app, tools
from brain import agent, llm, offline
from mouth import speaker


class MatcherTests(unittest.TestCase):
    def assertPlan(self, text, expected):
        self.assertEqual(offline.plan(text), expected, text)

    def test_common_commands(self):
        cases = {
            "Jarvis, what's slowing my laptop?": [("top_processes", {"by": "cpu"})],
            "what's using so much memory": [("top_processes", {"by": "memory"})],
            "how much disk space do I have": [("disk_space", {})],
            "what's my IP address": [("network_info", {})],
            "turn off wifi": [("set_wireless", {"device": "wifi", "state": "off"})],
            "turn bluetooth on please": [("set_wireless", {"device": "bluetooth", "state": "on"})],
            "disable wi-fi": [("set_wireless", {"device": "wifi", "state": "off"})],
            "switch to dark mode": [("set_dark_mode", {"state": "on"})],
            "turn off dark mode": [("set_dark_mode", {"state": "off"})],
            "set brightness to 40%": [("set_brightness", {"level": 40})],
            "dim the screen": [("set_brightness", {"change": "down"})],
            "close chrome": [("close_app", {"name": "chrome"})],
            "kill spotify": [("close_app", {"name": "spotify", "force": True})],
            "remind me in 10 minutes to drink water": [("set_reminder", {"minutes": 10, "message": "drink water"})],
            "remind me to call mom in 2 hours": [("set_reminder", {"minutes": 120, "message": "call mom"})],
            "what did I copy": [("read_clipboard", {})],
            "click the submit button": [("click_on", {"target": "submit"})],
            "press control s": [("press_keys", {"keys": "ctrl+s"})],
            "what did I download today": [("recent_files", {"days": 1, "folder": "downloads"})],
            "rename report to final report": [("rename_item", {"name": "report", "new_name": "final report"})],
            "unzip project": [("unzip_item", {"name": "project.zip"})],
            "empty the recycle bin": [("empty_recycle_bin", {})],
            "what are you working on": [("list_tasks", {})],
            "remember that my sister is Priya": [("remember", {"fact": "my sister is priya"})],
            "I'm going out": [("set_availability", {"status": "away"})],
        }
        for text, expected in cases.items():
            self.assertPlan(text, expected)

    def test_chained_commands(self):
        self.assertPlan("turn off wifi and set brightness to 30",
                        [("set_wireless", {"device": "wifi", "state": "off"}), ("set_brightness", {"level": 30})])

    def test_things_that_need_the_ai_are_not_matched(self):
        for text in ["write an essay about the sun", "type an essay about climate change", "summarize my mail",
                     "what is the capital of france", "play the iron man theme on youtube"]:
            self.assertIsNone(offline.plan(text), text)

    def test_handle_runs_tools_and_returns_confirmations(self):
        with patch.object(tools, "execute", side_effect=["Wi-Fi is off.", "Brightness set to 30%."]) as run:
            self.assertEqual(offline.handle("turn off wifi then set brightness to 30"),
                             "Wi-Fi is off. Brightness set to 30%.")
        self.assertEqual(run.call_count, 2)
        request = app.ConfirmationRequest("tool", {"kind": "empty_recycle_bin"}, "Type CONFIRM.")
        with patch.object(tools, "execute", return_value=request):
            self.assertIsInstance(offline.handle("empty the recycle bin"), app.ConfirmationRequest)


class QueueTests(unittest.TestCase):
    def setUp(self):
        offline.clear_queue()

    def tearDown(self):
        offline.clear_queue()

    def test_queue_limit_list_and_clear(self):
        self.assertIn("as soon as the internet is back", offline.queue_request("summarize my mail"))
        for n in range(offline.QUEUE_LIMIT - 1):
            offline.queue_request(f"request {n}")
        self.assertIn("already have", offline.queue_request("one too many"))
        self.assertIn("summarize my mail", offline.handle("what's waiting"))
        self.assertEqual(offline.handle("clear the queue"), f"Cleared {offline.QUEUE_LIMIT} waiting requests.")

    def test_old_requests_expire(self):
        offline.queue_request("old one")
        offline._queue[0] = ("old one", "typed", time.time() - offline.QUEUE_MAX_AGE - 1)
        self.assertEqual(offline.take_queue(), [])


class AgentOfflineTests(unittest.TestCase):
    def setUp(self):
        offline.clear_queue()
        llm.CONVERSATION_HISTORY.clear()
        self.offline_reply = (llm.offline_message(), False)

    def tearDown(self):
        offline.clear_queue()
        llm.CONVERSATION_HISTORY.clear()

    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "k"})
    def test_offline_command_runs_without_the_model(self):
        with patch.object(llm, "complete", return_value=(llm.offline_message(), False)):
            with patch.object(tools, "execute", return_value="Wi-Fi is on.") as run:
                self.assertEqual(agent.handle("turn on wifi"), "Wi-Fi is on.")
        run.assert_called_once_with("set_wireless", {"device": "wifi", "state": "on"})

    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "k"})
    def test_ai_request_is_queued_when_offline(self):
        with patch.object(llm, "complete", return_value=(llm.offline_message(), False)):
            reply = agent.handle("write an essay about the sun in notepad")
        self.assertIn("internet is back", reply)
        self.assertEqual(offline.queued(), ["write an essay about the sun in notepad"])

    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "k"})
    def test_short_voice_fragments_stay_quiet_offline(self):
        with patch.object(llm, "complete", return_value=(llm.offline_message(), False)):
            self.assertEqual(agent.handle("uh huh", source="voice"), "")
        self.assertEqual(offline.queued(), [])

    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "", "OPENROUTER_API_KEY": "", "XAI_API_KEY": ""})
    def test_without_any_provider_it_explains_setup_instead_of_queueing(self):
        with patch.object(llm, "complete", return_value=(llm.offline_message(), False)):
            reply = agent.handle("write an essay about the sun")
        self.assertIn("No AI provider is set up", reply)
        self.assertEqual(offline.queued(), [])

    def test_watcher_runs_queue_when_back_online(self):
        offline.queue_request("summarize my mail")
        ran = []
        with patch.object(offline, "_watcher", None):
            with patch.object(offline.time, "sleep", side_effect=[None, SystemExit]):
                try:
                    offline.start_watcher(lambda: True, lambda text, source: ran.append(text), interval=0)
                    offline._watcher.join(1)
                except SystemExit:
                    pass
        self.assertEqual(ran, ["summarize my mail"])


class OfflineVoiceTests(unittest.TestCase):
    def setUp(self):
        speaker._neural_down_until = 0.0

    def tearDown(self):
        speaker._neural_down_until = 0.0

    def test_after_a_neural_failure_the_offline_voice_is_used_straight_away(self):
        with patch.object(speaker, "_speak_neural", side_effect=OSError("no internet")) as neural, \
                patch.object(speaker, "_speak_windows") as windows:
            speaker.speak("First reply.")
            speaker.speak("A second, longer reply that is not in the cache at all.")
        neural.assert_called_once()
        self.assertEqual(windows.call_count, 2)


class FolderTests(unittest.TestCase):
    def setUp(self):
        offline._pending_folder.clear()

    def test_folder_phrasings(self):
        cases = {
            "create folder capstone": [("create_folder", {"name": "capstone"})],
            "make a folder capstone on desktop": [("create_folder", {"name": "capstone", "location": "desktop"})],
            "create a new folder called notes in documents": [("create_folder", {"name": "notes", "location": "documents"})],
            "new folder called test": [("create_folder", {"name": "test"})],
            "make a folder named drafts inside the capstone folder":
                [("create_folder", {"name": "drafts", "location": "capstone folder"})],
        }
        for text, expected in cases.items():
            self.assertEqual(offline.plan(text), expected, text)

    def test_asks_for_a_name_then_uses_it(self):
        self.assertEqual(offline.handle("create a new folder in documents"), "What should I call the new folder?")
        with patch.object(tools, "execute", return_value="Created the capstone folder.") as run:
            self.assertEqual(offline.handle("name it capstone"), "Created the capstone folder.")
        run.assert_called_once_with("create_folder", {"name": "capstone", "location": "documents"})
        self.assertIsNone(offline.handle("name it again"))
