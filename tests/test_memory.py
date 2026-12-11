import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from automation import tools
from brain import agent, memory


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "memory.json"
        self.env = patch.dict(os.environ, {"JARVIS_MEMORY_FILE": str(self.path)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()

    def test_remember_survives_reload_and_skips_duplicates(self):
        self.assertIn("remember", memory.remember("Sarthak's sister is Priya"))
        self.assertEqual(memory.remember("sarthak's  sister is priya"), "I already know that.")
        self.assertEqual([f["text"] for f in memory.load()], ["Sarthak's sister is Priya"])
        self.assertTrue(self.path.exists())

    def test_forget_by_topic_and_everything(self):
        memory.remember("Priya is my sister")
        memory.remember("I like dark mode")
        self.assertIn("Forgot 1 thing about Priya", memory.forget("Priya"))
        self.assertEqual(len(memory.load()), 1)
        self.assertIn("don't have anything", memory.forget("Rahul"))
        memory.forget("everything")
        self.assertEqual(memory.load(), [])

    def test_recall(self):
        self.assertIn("haven't saved", memory.recall())
        memory.remember("My capstone project is about drones")
        self.assertIn("drones", memory.recall("capstone"))

    def test_facts_reach_the_planner_prompt(self):
        self.assertNotIn("What you remember", agent._planner_prompt())
        memory.remember("Sarthak prefers short answers")
        self.assertIn("- Sarthak prefers short answers", agent._planner_prompt())

    def test_tools_wrap_memory(self):
        self.assertIn("remember", tools.execute("remember", {"fact": "I use VS Code"}))
        self.assertIn("VS Code", tools.execute("recall", {}))
        with self.assertRaises(tools.ToolError):
            tools.execute("remember", {"fact": "   "})

    def test_corrupt_file_reads_as_empty(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(memory.load(), [])


class MemoryEverywhereTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"JARVIS_MEMORY_FILE": str(Path(self.folder.name) / "m.json")})
        self.env.start()

    def tearDown(self):
        from brain import llm

        llm._history_path = None
        llm.CONVERSATION_HISTORY.clear()
        self.env.stop()
        self.folder.cleanup()

    def test_facts_reach_cloud_local_and_chat_prompts(self):
        from brain import persona

        memory.remember("Sarthak studies at VIT")
        self.assertIn("Sarthak studies at VIT", agent._planner_prompt())
        self.assertIn("Sarthak studies at VIT", agent._local_planner_prompt())
        self.assertIn("Sarthak studies at VIT", persona.chat_prompt())
        self.assertIn("mini Claude", agent._local_planner_prompt())

    def test_offline_rules_read_and_write_the_same_memory(self):
        from brain import offline

        self.assertIn("remember", offline.handle("remember that my exam is on friday"))
        self.assertIn("exam is on friday", offline.handle("what do you know about me"))
        self.assertIn("Forgot", offline.handle("forget exam"))

    def test_conversation_survives_a_restart(self):
        from brain import llm

        path = Path(self.folder.name) / "history.json"
        llm.CONVERSATION_HISTORY.clear()
        llm.keep_history_between_runs(path)
        llm.remember_exchange("my favourite colour is blue", "Noted.")
        llm.CONVERSATION_HISTORY.clear()
        llm.keep_history_between_runs(path)
        self.assertEqual(llm.CONVERSATION_HISTORY[0]["content"], "my favourite colour is blue")
