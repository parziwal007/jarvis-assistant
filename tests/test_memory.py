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
