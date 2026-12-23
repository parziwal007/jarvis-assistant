import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from automation import tools
from brain import agent, answer_cache, llm


def plan(actions=(), reply=""):
    return json.dumps({"actions": list(actions), "reply": reply})


class CacheTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"JARVIS_ANSWER_CACHE": "on",
                                           "JARVIS_CACHE_FILE": str(Path(self.folder.name) / "cache.sqlite3")})
        self.env.start()
        llm.CONVERSATION_HISTORY.clear()

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()
        llm.CONVERSATION_HISTORY.clear()


class WhatIsStoredTests(CacheTestCase):
    def test_standalone_questions_are_cacheable(self):
        for text in ["What is photosynthesis?", "Jarvis, explain how a black hole forms",
                     "who wrote the Mahabharata", "open spotify and play lofi beats"]:
            self.assertTrue(answer_cache.cacheable_request(text), text)

    def test_time_sensitive_contextual_and_personal_requests_are_not(self):
        for text in ["what time is it", "what's the weather in Delhi", "any news about India today",
                     "check my mail", "what's on my screen", "open it", "do that again", "yes",
                     "what's my name", "tell me a joke", "what's the latest iPhone", "summarize what I copied",
                     "hi"]:
            self.assertFalse(answer_cache.cacheable_request(text), text)

    def test_only_harmless_single_round_plans_are_storable(self):
        self.assertTrue(answer_cache.plan_is_storable({"actions": [], "reply": "It's a gas giant."}))
        self.assertTrue(answer_cache.plan_is_storable(
            {"actions": [{"tool": "open_app", "args": {"name": "spotify"}},
                         {"tool": "set_volume", "args": {"level": 30}}], "reply": "On it."}))
        for unsafe in ["delete_item", "whatsapp_message", "run_powershell", "write_in_notepad", "draft_email"]:
            self.assertFalse(answer_cache.plan_is_storable(
                {"actions": [{"tool": unsafe, "args": {}}], "reply": "ok"}), unsafe)
        self.assertFalse(answer_cache.plan_is_storable({"actions": [{"tool": "web_search", "args": {}}],
                                                        "reply": "", "continue": True}))
        self.assertFalse(answer_cache.plan_is_storable({"actions": [{"tool": "open_app", "args": {}}],
                                                        "reply": "", "background": True}))
        self.assertFalse(answer_cache.plan_is_storable({"actions": [], "reply": ""}))

    def test_store_and_lookup_round_trip_survives_a_new_connection(self):
        p = {"actions": [], "reply": "Plants turning light into food."}
        self.assertTrue(answer_cache.store("What is photosynthesis?", True, "fp", p, plan(reply=p["reply"])))
        self.assertEqual(json.loads(answer_cache.lookup("what is photosynthesis", True, "fp"))["reply"], p["reply"])
        self.assertIsNone(answer_cache.lookup("what is photosynthesis", False, "fp"))  # typed answers differ
        self.assertIsNone(answer_cache.lookup("what is photosynthesis", True, "other"))  # prompt changed

    def test_offline_model_answers_are_not_stored(self):
        p = {"actions": [], "reply": "Something."}
        self.assertFalse(answer_cache.store("what is photosynthesis", True, "fp", p, plan(reply="x"), "local"))

    def test_entries_expire(self):
        p = {"actions": [], "reply": "Answer."}
        with patch.dict(os.environ, {"JARVIS_ANSWER_CACHE_HOURS": "1"}):
            answer_cache.store("what is photosynthesis", True, "fp", p, plan(reply="Answer."))
        with patch.object(answer_cache.time, "time", return_value=answer_cache.time.time() + 3601):
            self.assertIsNone(answer_cache.lookup("what is photosynthesis", True, "fp"))

    def test_turned_off(self):
        with patch.dict(os.environ, {"JARVIS_ANSWER_CACHE": "off"}):
            self.assertFalse(answer_cache.store("what is photosynthesis", True, "fp",
                                                {"actions": [], "reply": "A."}, plan(reply="A.")))
            self.assertIsNone(answer_cache.lookup("what is photosynthesis", True, "fp"))


class AgentUsesTheCacheTests(CacheTestCase):
    def test_second_ask_is_answered_without_a_model_call(self):
        with patch.object(llm, "complete", return_value=(plan(reply="Plants make food from light."), True)) as ask, \
                patch.object(llm, "last_source", return_value="cloud"):
            self.assertEqual(agent.handle("what is photosynthesis"), "Plants make food from light.")
            self.assertEqual(agent.handle("Jarvis, what is photosynthesis?"), "Plants make food from light.")
        self.assertEqual(ask.call_count, 1)

    def test_cached_harmless_plan_runs_its_commands_again(self):
        steps = [{"tool": "open_app", "args": {"name": "spotify"}}]
        with patch.object(llm, "complete", return_value=(plan(steps, "Opening Spotify."), True)) as ask, \
                patch.object(llm, "last_source", return_value="cloud"), \
                patch.object(llm, "is_online", return_value=True), \
                patch.object(tools, "execute", return_value="Opened Spotify.") as run:
            agent.handle("launch spotify for work")
            agent.handle("launch spotify for work")
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(run.call_count, 2)

    def test_teaching_a_skill_starts_a_fresh_cache(self):
        steps = [{"tool": "open_app", "args": {"name": "spotify"}}]
        skill = {"name": "Focus", "when": "launch focus mode", "triggers": [], "steps": "1. set_volume 0", "lessons": []}
        with patch.object(llm, "complete", return_value=(plan(steps, "Opening Spotify."), True)) as ask, \
                patch.object(llm, "last_source", return_value="cloud"), \
                patch.object(llm, "is_online", return_value=True), \
                patch.object(tools, "execute", return_value="Opened Spotify."):
            agent.handle("launch focus mode")
            with patch.object(agent.skills, "load_all", return_value=[skill]):
                agent.handle("launch focus mode")
        self.assertEqual(ask.call_count, 2)

    def test_unsafe_plans_always_ask_the_model(self):
        steps = [{"tool": "write_in_notepad", "args": {"write_about": "a haiku about rain"}}]
        with patch.object(llm, "complete", return_value=(plan(steps, "Writing."), True)) as ask, \
                patch.object(llm, "last_source", return_value="cloud"), \
                patch.object(tools, "execute", return_value="Wrote it."):
            agent.handle("write a haiku about rain in notepad")
            agent.handle("write a haiku about rain in notepad")
        self.assertEqual(ask.call_count, 2)

    def test_saying_its_wrong_drops_the_cached_answer(self):
        with patch.object(llm, "complete", side_effect=[(plan(reply="Wrong answer."), True),
                                                        (plan(reply="Sorry, let me fix that."), True),
                                                        (plan(reply="Right answer."), True)]) as ask, \
                patch.object(llm, "last_source", return_value="cloud"):
            agent.handle("how tall is mount everest")
            agent.handle("that's wrong")
            self.assertEqual(agent.handle("how tall is mount everest"), "Right answer.")
        self.assertEqual(ask.call_count, 3)


class StablePromptPrefixTests(unittest.TestCase):
    def test_planner_prompt_starts_with_the_same_text_every_time(self):
        first = agent._planner_prompt(True, "what is photosynthesis")
        second = agent._planner_prompt(True, "remind me about my sister's birthday")
        static = agent._planner_static(True)
        self.assertTrue(first.startswith(static) and second.startswith(static))
        self.assertIn("You can operate the laptop with these tools", static)
        self.assertNotIn("Current local date and time", static)  # the clock changes every minute
        self.assertGreater(len(static), len(first) * 0.8)

    def test_local_prompt_also_keeps_the_clock_out_of_the_fixed_part(self):
        static = agent._local_planner_static(False)
        self.assertTrue(agent._local_planner_prompt(False, "hello").startswith(static))
        self.assertNotIn("Current local date and time", static)


if __name__ == "__main__":
    unittest.main()
