import datetime
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from automation import tools
from brain import agent, llm, memory, persona, profile, router


class RouterTests(unittest.TestCase):
    def test_quick_commands_stay_fast(self):
        for text in ("open spotify", "Jarvis, set the volume to 30", "play lofi on youtube", "thanks", "pause"):
            self.assertEqual(router.choose(text), router.FAST, text)

    def test_everyday_file_and_laptop_chores_stay_fast(self):
        for text in ("move report.docx to documents", "create a folder called projects on desktop",
                     "find my resume file", "rename the essay to final essay", "set brightness to 60",
                     "turn off wifi", "copy the code folder to my pendrive", "delete the old report"):
            self.assertEqual(router.choose(text), router.FAST, text)

    def test_big_jobs_go_smart(self):
        for text in ("find every hotel in goa without a website and build them one",
                     "open each pdf in downloads and summarize it"):
            self.assertEqual(router.choose(text), router.SMART, text)

    def test_thinking_requests_go_smart(self):
        for text in ("why is my laptop so slow lately", "explain how async works in python",
                     "help me decide between a mac and a thinkpad for college",
                     "check my mail and then reply to anything urgent from my professor",
                     "that's wrong, think again"):
            self.assertEqual(router.choose(text), router.SMART, text)

    def test_later_rounds_and_data_go_smart(self):
        self.assertEqual(router.choose("open it", round_number=2, saw_data=True), router.SMART)
        self.assertEqual(router.choose("open it", round_number=3), router.SMART)

    def test_env_forces_a_mode(self):
        with patch.dict(os.environ, {"JARVIS_ROUTING": "fast"}):
            self.assertEqual(router.choose("explain quantum computing step by step"), router.FAST)
        with patch.dict(os.environ, {"JARVIS_ROUTING": "smart"}):
            self.assertEqual(router.choose("open spotify"), router.SMART)


class _ProfileFile(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        folder = Path(self.folder.name)
        self.env = patch.dict(os.environ, {
            "JARVIS_PROFILE_FILE": str(folder / "profile.json"), "JARVIS_DIARY_FILE": str(folder / "diary.json"),
            "JARVIS_MEMORY_FILE": str(folder / "memory.json"), "JARVIS_USER_NAME": "Sarthak",
            "JARVIS_ADDRESS": "", "JARVIS_LEARNING": "on", "JARVIS_REFLECT": "off"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()


class ProfileTests(_ProfileFile):
    def test_defaults_to_the_users_name(self):
        self.assertEqual(profile.preference("address"), "name")
        self.assertIn("Call them Sarthak", profile.prompt_section("hi"))
        self.assertTrue(all("sir" not in reply.lower() for reply in persona.wake_replies("Sarthak")))

    def test_spoken_preferences_change_the_prompt(self):
        self.assertIn("sir", profile.set_preference("call me", "sir"))
        self.assertIn("\"sir\"", profile.prompt_section())
        self.assertIn("Yes, sir?", persona.wake_replies("Sarthak"))
        profile.set_preference("verbosity", "shorter")
        self.assertIn("want it short", profile.prompt_section())
        profile.set_preference("jokes", "none")
        self.assertIn("No jokes", profile.prompt_section())
        with self.assertRaises(ValueError):
            profile.set_preference("colour", "blue")

    def test_style_notes_dedupe_and_forget(self):
        self.assertIn("Noted", profile.learn("Wants a confirmation before anything is sent"))
        self.assertIn("already", profile.learn("wants a confirmation before anything is sent."))
        self.assertIn("confirmation before anything", profile.prompt_section())
        self.assertIn("Forgotten", profile.forget("confirmation"))
        self.assertEqual(profile.load()["notes"], [])

    def test_habits_are_counted_and_described(self):
        night = datetime.datetime(2026, 12, 16, 23, 30)
        for _ in range(16):
            profile.observe("open vs code", "voice", ["open_app"], "Opening VS Code.", now=night)
        for _ in range(4):
            profile.note_cut_off()
        section = profile.prompt_section("hi", now=night)
        self.assertIn("11 PM", section)
        self.assertIn("open app", section)
        self.assertIn("cut you off", section)
        self.assertEqual(profile.effective_verbosity(), "short")
        self.assertIn("usually on the laptop", profile.describe())

    def test_learning_can_be_turned_off(self):
        with patch.dict(os.environ, {"JARVIS_LEARNING": "off"}):
            profile.observe("open spotify", "voice", ["open_app"], "ok")
        self.assertEqual(profile.load()["stats"], {})

    def test_mood_and_language(self):
        self.assertEqual(profile.mood("ugh, why can't you open it"), "frustrated")
        self.assertEqual(profile.mood("quickly open chrome"), "rushed")
        self.assertEqual(profile.mood("i'm so tired today"), "low")
        self.assertIn("frustrated", profile.prompt_section("this is useless!!"))
        self.assertTrue(profile.is_hinglish("bhai mera laptop slow hai"))
        self.assertFalse(profile.is_hinglish("open my project folder"))

    def test_reflection_saves_notes_and_facts_but_not_secrets(self):
        for number in range(6):
            profile.observe(f"request {number}", "typed", [], "ok")
        answer = json.dumps({"notes": ["Likes the answer first, then one line of why", "His password is hunter2"],
                             "facts": ["Sarthak is building a drone for his capstone", "OTP is 123456"],
                             "drop": []})
        with patch.object(llm, "complete", return_value=(answer, True)):
            learned = profile.reflect()
        self.assertEqual(learned, ["Likes the answer first, then one line of why"])
        self.assertEqual([f["text"] for f in memory.load()], ["Sarthak is building a drone for his capstone"])
        self.assertEqual(profile.load()["since_reflection"], 0)

    def test_broken_profile_file_never_breaks_the_prompt(self):
        Path(os.environ["JARVIS_PROFILE_FILE"]).write_text("{not json", encoding="utf-8")
        self.assertIn("Jarvis", persona.personality("hello"))


class MemoryRecallTests(_ProfileFile):
    def test_relevant_facts_come_first_even_when_old(self):
        memory.remember("Sarthak's capstone project is a delivery drone")
        for number in range(60):
            memory.remember(f"Filler fact number {number} about nothing in particular")
        with patch.object(memory, "PROMPT_FACTS", 10):
            section = memory.prompt_section("how is my drone capstone going")
        self.assertIn("delivery drone", section)
        self.assertIn("Filler fact number 59", section)  # newest facts still come along

    def test_diary_answers_what_did_we_do_yesterday(self):
        yesterday = datetime.datetime.now() - datetime.timedelta(days=1)
        memory.log_day("open the capstone folder in vs code", "Opening it in VS Code.", when=yesterday)
        memory.log_day("write a report on drone batteries", "Writing it.", when=yesterday)
        section = memory.prompt_section("what did we do yesterday?")
        self.assertIn("drone batteries", section)
        self.assertEqual(memory.diary_section("open spotify"), "")
        self.assertIn("capstone folder", memory.recall_day("yesterday"))
        self.assertIn("don't have anything written", memory.recall_day("today"))

    def test_recall_day_tool_returns_data_for_the_model(self):
        memory.log_day("play lofi", "Playing.")
        self.assertIsInstance(tools.execute("recall_day", {"day": "today"}), tools.ToolData)


class SmartModelTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "k", "JARVIS_CLOUD_PROVIDER": "gemini",
                                           "JARVIS_GEMINI_SMART_MODEL": "gemini-pro-latest"})
        self.env.start()
        self.addCleanup(self.env.stop)
        reach = patch.object(llm, "is_internet_available", return_value=True)
        reach.start()
        self.addCleanup(reach.stop)

    def test_smart_tier_asks_the_stronger_model(self):
        calls = []

        def fake(messages, system_prompt=None, max_tokens=None, json_mode=False, model=None, timeout=20):
            calls.append(model)
            return model or "fast", "answer"
        with patch.object(llm, "_request_gemini", side_effect=fake):
            self.assertEqual(llm.complete([{"role": "user", "content": "x"}], "S", tier="smart"), ("answer", True))
            llm.complete([{"role": "user", "content": "x"}], "S")
        self.assertEqual(calls, ["gemini-pro-latest", None])

    def test_smart_model_failure_falls_back_to_fast(self):
        def fake(messages, system_prompt=None, max_tokens=None, json_mode=False, model=None, timeout=20):
            if model == "gemini-pro-latest":
                raise RuntimeError("Gemini API returned HTTP 404: no such model")
            return "fast", "fast answer"
        with patch.object(llm, "_request_gemini", side_effect=fake):
            self.assertEqual(llm.complete([{"role": "user", "content": "x"}], "S", tier="smart"),
                             ("fast answer", True))

    def test_slow_smart_model_falls_back_to_fast_not_local(self):
        def fake(messages, system_prompt=None, max_tokens=None, json_mode=False, model=None, timeout=20):
            if model == "gemini-pro-latest":
                raise TimeoutError("The read operation timed out")
            return "fast", "fast answer"
        with patch.object(llm, "_request_gemini", side_effect=fake), \
                patch.object(llm, "mark_unreachable") as unreachable, \
                patch.object(llm.local_model, "chat") as local:
            self.assertEqual(llm.complete([{"role": "user", "content": "x"}], "S", tier="smart"),
                             ("fast answer", True))
        unreachable.assert_not_called()
        local.assert_not_called()

    def test_agent_routes_by_request(self):
        reply = json.dumps({"actions": [], "reply": "Sure."})
        with patch.object(llm, "complete", return_value=(reply, True)) as complete:
            agent.handle("open spotify")
            agent.handle("explain why my python script keeps running out of memory")
        self.assertEqual([c.kwargs["tier"] for c in complete.call_args_list], ["fast", "smart"])
        llm.CONVERSATION_HISTORY.clear()


if __name__ == "__main__":
    unittest.main()
