import json
import threading
import time
import unittest
from unittest.mock import patch

import main
from automation import app, tools
from brain import agent, llm, tasks


def wait_until(check, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


class TaskManagerTests(unittest.TestCase):
    def setUp(self):
        tasks.reset()
        self.heard = []
        self.away = False
        tasks.configure(self.heard.append, lambda: self.away)
        self.batch = patch.object(tasks, "BATCH_SECONDS", 0.05)
        self.batch.start()

    def tearDown(self):
        self.batch.stop()
        tasks.reset()
        tasks.configure(None, None)

    def test_result_is_announced(self):
        tasks.start("Essay on the sun", lambda cancel: "Saved it in Notepad.")
        self.assertTrue(wait_until(lambda: self.heard))
        self.assertEqual(self.heard, ["Background task finished. Essay on the sun: Saved it in Notepad."])

    def test_results_finishing_together_are_batched(self):
        gate = threading.Event()
        tasks.start("Mail summary", lambda cancel: gate.wait() and "3 new mails.")
        tasks.start("Code review", lambda cancel: gate.wait() and "No bugs found.")
        gate.set()
        self.assertTrue(wait_until(lambda: self.heard))
        self.assertEqual(len(self.heard), 1)
        self.assertIn("2 background tasks finished", self.heard[0])

    def test_results_are_held_while_away(self):
        self.away = True
        tasks.start("Mail summary", lambda cancel: "3 new mails.")
        self.assertTrue(wait_until(lambda: tasks._held))
        self.assertEqual(self.heard, [])
        self.assertEqual(tasks.take_held(), "While you were away: Mail summary: 3 new mails.")
        self.assertEqual(tasks.take_held(), "")

    def test_running_limit_list_and_cancel(self):
        gate = threading.Event()
        def slow(cancel):
            gate.wait(2)
            return "finished"
        tasks.start("first job", slow)
        tasks.start("second job", slow)
        with self.assertRaises(RuntimeError):
            tasks.start("third job", slow)
        self.assertIn("first job", tasks.describe())
        self.assertIn("Cancelling second job", tasks.cancel())
        self.assertIn("Cancelling first job", tasks.cancel("first"))
        gate.set()
        self.assertTrue(wait_until(lambda: not tasks.running()))
        time.sleep(0.1)
        self.assertEqual(self.heard, [])  # cancelled tasks stay quiet

    def test_failure_is_reported(self):
        def broken(cancel):
            raise ValueError("disk full")
        tasks.start("Backup", broken)
        self.assertTrue(wait_until(lambda: self.heard))
        self.assertIn("Backup failed: disk full", self.heard[0])


class BackgroundAgentTests(unittest.TestCase):
    def setUp(self):
        tasks.reset()
        llm.CONVERSATION_HISTORY.clear()
        self.heard = []
        tasks.configure(self.heard.append, lambda: False)
        self.batch = patch.object(tasks, "BATCH_SECONDS", 0.05)
        self.batch.start()

    def tearDown(self):
        self.batch.stop()
        tasks.reset()
        tasks.configure(None, None)
        llm.CONVERSATION_HISTORY.clear()

    def test_background_plan_returns_at_once_and_reports_later(self):
        gate = threading.Event()
        plan = json.dumps({"actions": [{"tool": "review_code", "args": {"question": "find bugs"}}],
                           "reply": "Reviewing your code.", "done": True, "background": True,
                           "task_title": "Code review"})
        def review(name, args):
            gate.wait(2)
            return "Found one bug in app.js."
        with patch.object(llm, "complete", return_value=(plan, True)):
            with patch.object(tools, "execute", side_effect=review):
                reply = agent.handle("review my code in the background")
                self.assertIn("Reviewing your code", reply)
                self.assertIn("tell you when it's done", reply)
                self.assertEqual(self.heard, [])
                gate.set()
                self.assertTrue(wait_until(lambda: self.heard))
        self.assertEqual(self.heard, ["Background task finished. Code review: Found one bug in app.js."])

    def test_confirmation_tools_never_run_in_background(self):
        plan = json.dumps({"actions": [{"tool": "power_action", "args": {"action": "restart"}}],
                           "reply": "", "background": True})
        with patch.object(llm, "complete", return_value=(plan, True)):
            response = agent.handle("restart in the background")
        self.assertIsInstance(response, app.ConfirmationRequest)
        self.assertEqual(tasks.running(), [])

    def test_held_results_are_added_to_the_next_reply(self):
        tasks._held.append("Mail summary: 3 new mails.")
        with patch.object(main.app, "trigger_action", return_value="Opened Notepad."):
            response, _ = main.handle_command("open notepad")
        self.assertEqual(response, "Opened Notepad. While you were away: Mail summary: 3 new mails.")

    def test_background_confirmation_becomes_the_pending_action(self):
        request = app.ConfirmationRequest("power", {"action": "restart"}, "Type CONFIRM to restart.")
        tasks._set_confirmation(request)
        main._PENDING_ACTION = None
        try:
            response, _ = main.handle_command("cancel")
            self.assertEqual(response, "Cancelled the pending action.")
        finally:
            main._PENDING_ACTION = None
