import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from automation import tools
from brain import agent, llm, skills


def plan(actions=(), reply="", **extra):
    return json.dumps({"actions": list(actions), "reply": reply, **extra})


class SkillTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "skills"
        self.env = patch.dict(os.environ, {"JARVIS_SKILLS_DIR": str(self.path),
                                           "JARVIS_MEMORY_FILE": str(Path(self.folder.name) / "memory.json")})
        self.env.start()
        skills.discard_draft()
        skills._last_used["slug"] = None
        llm.CONVERSATION_HISTORY.clear()

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()
        skills.discard_draft()
        skills._last_used["slug"] = None
        llm.CONVERSATION_HISTORY.clear()


class SkillStoreTests(SkillTestCase):
    def test_learn_writes_a_readable_markdown_file(self):
        self.assertIn("Learned", skills.learn("Start my day", "open_app VS Code\nget_schedule today",
                                              when="When I say start my day", triggers="start my day, morning"))
        text = (self.path / "start-my-day.md").read_text(encoding="utf-8")
        self.assertIn("name: Start my day", text)
        self.assertIn("1. open_app VS Code\n2. get_schedule today", text)
        skill = skills.find("start my day")
        self.assertEqual(skill["triggers"], ["start my day", "morning"])
        self.assertEqual(skill["source"], "taught")
        self.assertIn("Start my day", skills.describe())
        self.assertIn("get_schedule today", skills.show("start my day"))

    def test_learning_the_same_name_updates_and_keeps_lessons(self):
        skills.learn("Start my day", "open_app VS Code")
        skills.improve("start my day", "Open Spotify last")
        self.assertIn("Updated", skills.learn("start my day", ["open_app Chrome", "open_app Spotify"]))
        skill = skills.find("start my day")
        self.assertIn("1. open_app Chrome", skill["steps"])
        self.assertEqual(len(skill["lessons"]), 1)
        self.assertEqual(len(skills.load_all()), 1)

    def test_steps_sent_as_a_list_string_are_numbered(self):
        skills.learn("Clean up", "['empty_recycle_bin', 'clean_temp_files']")
        self.assertEqual(skills.find("clean up")["steps"], "1. empty_recycle_bin\n2. clean_temp_files")

    def test_improve_refines_the_skill_just_used(self):
        skills.learn("Focus mode", "set_volume 0")
        with self.assertRaises(ValueError):
            skills.improve(None, "also close Discord")
        skills.mark_used("focus-mode")
        self.assertIn("Focus mode", skills.improve(None, "also close Discord"))
        self.assertIn("also close Discord", skills.find("focus mode")["lessons"][0])
        self.assertIn("already", skills.improve(None, "also close Discord"))
        self.assertEqual(skills.find("focus mode")["uses"], 1)

    def test_edit_and_rename(self):
        skills.learn("Focus mode", "set_volume 0")
        skills.edit("focus mode", steps="set_volume 0\nclose_app discord", new_name="Deep work")
        self.assertIsNone(skills.find("focus mode"))
        self.assertIn("close_app discord", skills.find("deep work")["steps"])
        self.assertFalse((self.path / "focus-mode.md").exists())

    def test_forget_keeps_a_copy_aside(self):
        skills.learn("Focus mode", "set_volume 0")
        self.assertIn("Forgot", skills.forget("focus mode"))
        self.assertEqual(skills.load_all(), [])
        self.assertEqual(len(list((self.path / ".forgotten").glob("focus-mode-*.md"))), 1)
        self.assertIn("don't have", skills.forget("focus mode"))

    def test_bad_input_is_refused(self):
        with self.assertRaises(ValueError):
            skills.learn("", "x")
        with self.assertRaises(ValueError):
            skills.learn("Name", "")
        with self.assertRaises(ValueError):
            skills.improve("nothing here", "x")

    def test_relevant_picks_matching_skills_only(self):
        skills.learn("Start my day", "open_app VS Code", triggers="start my day")
        skills.learn("Focus mode", "set_volume 0", when="When I need to concentrate")
        self.assertEqual([s["slug"] for s in skills.relevant("jarvis start my day please")], ["start-my-day"])
        self.assertEqual([s["slug"] for s in skills.relevant("turn on focus mode")], ["focus-mode"])
        self.assertEqual(skills.relevant("what's the weather"), [])

    def test_prompt_section_has_full_matching_skill_and_names_of_others(self):
        self.assertEqual(skills.prompt_section("anything"), "")
        skills.learn("Start my day", "open_app VS Code", triggers="start my day")
        skills.learn("Focus mode", "set_volume 0")
        skills.mark_used("start-my-day")
        skills.improve(None, "open Spotify last")
        section = skills.prompt_section("start my day")
        self.assertIn('skill "start-my-day"', section)
        self.assertIn("open_app VS Code", section)
        self.assertIn("open Spotify last", section)
        self.assertIn("Other skills you know", section)
        self.assertIn("Focus mode", section)
        self.assertNotIn("set_volume 0", section)

    def test_plugin_skill_keeps_user_lessons_on_reload(self):
        skills.register_plugin_skill("Notion", "Notes and docs in Notion", ["notion_search", "notion_create_page"])
        skills.improve("notion plugin", "Put new pages in the Inbox database")
        skills.register_plugin_skill("Notion", "Notes and docs in Notion", ["notion_search", "notion_create_page"])
        skill = skills.find("notion plugin")
        self.assertEqual(skill["source"], "plugin")
        self.assertIn("notion_create_page", skill["steps"])
        self.assertEqual(len(skill["lessons"]), 1)
        self.assertEqual(skills.relevant("search my notion for the essay")[0]["slug"], "notion-plugin")
        self.assertIsNone(skills.register_plugin_skill("Empty", "", []))

    def test_tools_are_registered(self):
        result = tools.execute("learn_skill", {"name": "Focus mode", "steps": ["set_volume 0", "close_app discord"]})
        self.assertIn("Learned", result)
        self.assertIn("Focus mode", tools.execute("list_skills"))
        self.assertIn("close_app discord", tools.execute("show_skill", {"name": "focus mode"}))
        with self.assertRaises(tools.ToolError):
            tools.execute("save_drafted_skill")
        self.assertIn("Forgot", tools.execute("forget_skill", {"name": "focus mode"}))


class AgentSkillTests(SkillTestCase):
    def test_matching_skill_reaches_both_planner_prompts(self):
        skills.learn("Start my day", "open_app VS Code\nget_schedule morning", triggers="start my day")
        self.assertIn("get_schedule morning", agent._planner_prompt(user_text="start my day"))
        self.assertIn("get_schedule morning", agent._local_planner_prompt(user_text="start my day"))
        self.assertNotIn("get_schedule morning", agent._planner_prompt(user_text="open spotify"))
        self.assertIn("learn_skill", agent._planner_prompt())

    def test_following_a_skill_counts_it_and_learns_from_a_failure(self):
        skills.learn("Start my day", "open_app VS Code", triggers="start my day")
        steps = [{"tool": "open_app", "args": {"name": "vs code"}}]
        with patch.object(llm, "complete", return_value=(plan(steps, "Starting.", skill="start-my-day"), True)):
            with patch.object(tools, "execute", side_effect=tools.ToolError("VS Code isn't installed")):
                reply = agent.handle("start my day")
        self.assertIn("couldn't finish", reply)
        skill = skills.find("start my day")
        self.assertEqual(skill["uses"], 1)
        self.assertIn("open_app failed", skill["lessons"][0])
        self.assertEqual(skills.last_used_name(), "Start my day")

    def test_offers_to_save_a_multi_step_task_and_saves_on_yes(self):
        steps = [{"tool": "open_app", "args": {"name": "vs code"}},
                 {"tool": "set_volume", "args": {"level": 20}},
                 {"tool": "get_schedule", "args": {"day": "today"}}]
        save = [{"tool": "save_drafted_skill", "args": {"name": "Work mode"}}]
        with patch.object(llm, "complete", side_effect=[(plan(steps, "Setting up."), True),
                                                        (plan(save, "Saving it."), True)]) as model:
            with patch.object(tools, "execute", side_effect=["Opened.", "Volume 20.", "Free all day."]):
                reply = agent.handle("get my laptop ready for work")
            self.assertIn("save that as a skill", reply)
            self.assertEqual(skills.load_all(), [])  # nothing saved without a yes
            self.assertIn("save_drafted_skill", agent._planner_prompt())
            reply = agent.handle("yes, call it work mode")
        self.assertIn("Learned a new skill: Work mode", reply)
        skill = skills.find("work mode")
        self.assertEqual(skill["source"], "drafted")
        self.assertIn("set_volume(level=20)", skill["steps"])
        self.assertEqual(model.call_count, 2)

    def test_offer_is_dropped_when_the_user_moves_on(self):
        steps = [{"tool": "open_app", "args": {"name": n}} for n in ("a", "b", "c")]
        with patch.object(llm, "complete", side_effect=[(plan(steps, "Opening."), True),
                                                        (plan([], "It's sunny."), True)]):
            with patch.object(tools, "execute", side_effect=["1", "2", "3"]):
                agent.handle("open my three apps")
            self.assertTrue(skills.pending_draft())
            agent.handle("what's the weather")
        self.assertEqual(skills.pending_draft(), {})

    def test_short_tasks_and_routines_get_no_offer(self):
        two = [{"tool": "open_app", "args": {"name": n}} for n in ("a", "b")]
        three = [{"tool": "open_app", "args": {"name": n}} for n in ("a", "b", "c")]
        with patch.object(llm, "complete", side_effect=[(plan(two, "Opening."), True),
                                                        (plan(three, "Opening."), True)]):
            with patch.object(tools, "execute", side_effect=["1", "2", "1", "2", "3"]):
                self.assertNotIn("skill", agent.handle("open two apps"))
                self.assertNotIn("skill", agent.handle("open three apps", source="routine"))

    def test_teaching_a_skill_is_not_offered_back_as_a_draft(self):
        teach = [{"tool": "learn_skill", "args": {"name": "Focus", "steps": "set_volume 0"}},
                 {"tool": "close_app", "args": {"name": "discord"}},
                 {"tool": "set_volume", "args": {"level": 0}}]
        with patch.object(llm, "complete", return_value=(plan(teach, "Learning it."), True)):
            with patch.object(tools, "execute", side_effect=["Learned a new skill: Focus.", "Closed.", "Muted."]):
                reply = agent.handle("learn this: focus means close discord and mute")
        self.assertNotIn("save that as a skill", reply)

    def test_broken_skill_folder_never_stops_planning(self):
        with patch.object(skills, "prompt_section", side_effect=OSError("disk")):
            self.assertIn("Respond with ONE JSON object", agent._planner_prompt(user_text="hi"))


if __name__ == "__main__":
    unittest.main()
