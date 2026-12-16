import threading
import time
import unittest
from unittest.mock import patch

from automation import tools
from brain import agent, tasks
from ui import webview_ui


def wait_until(check, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


class FakeListener:
    def __init__(self):
        self.muted = []

    def listen(self):
        time.sleep(0.05)
        return ""

    def set_muted(self, value):
        self.muted.append(value)

    def is_awake(self):
        return False

    def mic_level(self):
        return 0.4


class StepLabelTests(unittest.TestCase):
    def test_known_tool_reads_like_a_sentence(self):
        self.assertEqual(webview_ui.step_label("open_app", {"name": "Spotify"}), "Opening Spotify")

    def test_unknown_tool_is_humanised(self):
        self.assertEqual(webview_ui.step_label("set_dark_mode", {"on": True}), "Set dark mode")

    def test_private_text_is_never_shown(self):
        label = webview_ui.step_label("whatsapp_message", {"message": "secret plans", "to": "Rahul"})
        self.assertNotIn("secret", label)
        self.assertIn("Rahul", label)

    def test_long_values_are_shortened(self):
        label = webview_ui.step_label("web_search", {"query": "x" * 100})
        self.assertLess(len(label), 70)


class TaskSnapshotTests(unittest.TestCase):
    def setUp(self):
        tasks.reset()

    def tearDown(self):
        tasks.reset()

    def test_running_and_finished_tasks_are_listed(self):
        release = threading.Event()
        slow = tasks.start("Slow job", lambda cancel: release.wait(2) and "")
        quick = tasks.start("Quick job", lambda cancel: "")
        self.assertTrue(wait_until(lambda: quick.status == "done"))
        shown = {item["title"]: item for item in tasks.snapshot()}
        self.assertEqual(shown["Slow job"]["status"], "running")
        self.assertEqual(shown["Quick job"]["status"], "done")
        release.set()
        self.assertTrue(wait_until(lambda: slow.status == "done"))

    def test_old_finished_tasks_drop_off(self):
        task = tasks.start("Old job", lambda cancel: "")
        self.assertTrue(wait_until(lambda: task.status == "done"))
        task.ended -= 120
        self.assertEqual(tasks.snapshot(), [])


class AgentStepListenerTests(unittest.TestCase):
    def tearDown(self):
        agent.step_listener = None

    def test_steps_are_reported_around_each_tool(self):
        seen = []
        agent.step_listener = lambda tool, args, status: seen.append((tool, status))
        with patch.object(tools, "execute", return_value="ok"):
            agent._run_actions([{"tool": "get_time", "args": {}}], "what time is it", 5)
        self.assertEqual(seen, [("get_time", "run"), ("get_time", "ok")])

    def test_a_failing_listener_never_breaks_the_agent(self):
        def broken(*_):
            raise RuntimeError("boom")

        agent.step_listener = broken
        with patch.object(tools, "execute", return_value="ok"):
            results, error, _ = agent._run_actions([{"tool": "get_time", "args": {}}], "time", 5)
        self.assertEqual(results, [("get_time", "ok")])
        self.assertIsNone(error)


class JarvisAppTests(unittest.TestCase):
    def make_app(self, handle):
        app = webview_ui.JarvisApp(handle, FakeListener(), lambda text: None)
        app.security = None
        threading.Thread(target=app._command_loop, daemon=True).start()
        self.addCleanup(lambda: setattr(app, "running", False))
        return app

    def drain(self, app, timeout=2.0):
        events, deadline = [], time.time() + timeout
        while time.time() < deadline:
            news = app.take_events()
            events += news["events"]
            if any(kind == "reply" for kind, _ in events):
                time.sleep(0.1)
                events += app.take_events()["events"]
                break
            time.sleep(0.02)
        return events

    def test_typed_command_shows_user_thinking_then_reply(self):
        app = self.make_app(lambda text, source: (f"echo {text}", False))
        app.submit("hello")
        kinds = [kind for kind, _ in self.drain(app)]
        self.assertEqual(kinds[:3], ["user", "state", "thinking"])
        self.assertIn("reply", kinds)
        self.assertTrue(wait_until(lambda: app.commands_done == 1))

    def test_poll_carries_mic_level(self):
        app = webview_ui.JarvisApp(lambda *a, **k: ("", False), FakeListener(), lambda text: None)
        self.assertAlmostEqual(app.take_events()["mic"], 0.4)

    def test_tool_steps_from_the_command_show_but_background_ones_do_not(self):
        def handle(text, source):
            agent._report_step("open_app", {"name": "Spotify"}, "ok")
            return "Done.", False

        app = self.make_app(handle)
        agent.step_listener = app._on_step
        self.addCleanup(setattr, agent, "step_listener", None)
        app.submit("open spotify")
        steps = [p for kind, p in self.drain(app) if kind == "step"]
        self.assertEqual(steps, [{"label": "Opening Spotify", "status": "ok"}])

        threading.Thread(target=agent._report_step, args=("open_app", {"name": "Word"}, "ok")).start()
        time.sleep(0.1)
        self.assertFalse([e for e in app.take_events()["events"] if e[0] == "step"])

    def test_classic_window_can_be_chosen(self):
        with patch.dict("os.environ", {"JARVIS_UI": "classic"}):
            self.assertFalse(webview_ui.available())


if __name__ == "__main__":
    unittest.main()


class StatusBatteryTests(unittest.TestCase):
    def _status(self, battery):
        app = webview_ui.JarvisApp(lambda *a, **k: ("", False), FakeListener(), lambda text: None)
        with patch("psutil.sensors_battery", return_value=battery):
            return app._status()

    def test_battery_is_reported_for_the_power_meter(self):
        from collections import namedtuple

        Battery = namedtuple("Battery", "percent secsleft power_plugged")
        status = self._status(Battery(18.6, 3600, False))
        self.assertEqual(status["battery"], {"percent": 19, "plugged": False})

    def test_desktop_without_battery_reports_none(self):
        self.assertIsNone(self._status(None)["battery"])


class TranscribingStateTests(unittest.TestCase):
    def test_shows_thinking_while_words_are_written_out(self):
        class Listener(FakeListener):
            transcribing = True

            def is_transcribing(self):
                return self.transcribing

        listener = Listener()
        app = webview_ui.JarvisApp(lambda text, source: ("", False), listener, lambda text: None)
        app.security = None
        self.assertEqual(app._resting_state(), "thinking")
        listener.transcribing = False
        self.assertEqual(app._resting_state(), "idle")
