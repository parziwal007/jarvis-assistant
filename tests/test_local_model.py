import io
import json
import os
import unittest
from unittest.mock import patch

from automation import tools
from brain import agent, llm, local_model, offline


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class PickModelTests(unittest.TestCase):
    def test_sizes_follow_memory(self):
        self.assertEqual(local_model.pick_model(ram_gb=8, vram_gb=0), "gemma4:e4b")
        self.assertEqual(local_model.pick_model(ram_gb=16, vram_gb=0), "gemma4:12b")
        self.assertEqual(local_model.pick_model(ram_gb=8, vram_gb=8), "gemma4:12b")
        self.assertEqual(local_model.pick_model(ram_gb=32, vram_gb=0), "gemma4:26b")
        self.assertEqual(local_model.pick_model(ram_gb=16, vram_gb=16), "gemma4:26b")

    def test_env_override_and_off(self):
        with patch.dict(os.environ, {"JARVIS_LOCAL_MODEL": "gpt-oss:20b"}):
            self.assertEqual(local_model.model_name(), "gpt-oss:20b")
        with patch.dict(os.environ, {"JARVIS_LOCAL_MODEL": "off"}):
            self.assertIsNone(local_model.model_name())
            self.assertFalse(local_model.available())


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"JARVIS_LOCAL_MODEL": "gemma4:12b"})
        self.env.start()
        local_model._status.update(checked=0.0, installed=None)

    def tearDown(self):
        self.env.stop()
        local_model._status.update(checked=0.0, installed=None)

    def test_available_only_when_the_model_is_pulled(self):
        tags = json.dumps({"models": [{"name": "gemma4:e4b"}]}).encode()
        with patch.object(local_model.urllib.request, "urlopen", return_value=FakeResponse(tags)):
            self.assertFalse(local_model.available())
            self.assertIn("ollama pull gemma4:12b", local_model.setup_hint())
        local_model._status["checked"] = 0.0
        tags = json.dumps({"models": [{"name": "gemma4:12b"}]}).encode()
        with patch.object(local_model.urllib.request, "urlopen", return_value=FakeResponse(tags)):
            self.assertTrue(local_model.available())

    def test_chat_sends_json_mode_images_and_no_thinking(self):
        sent = {}

        def fake_urlopen(request, timeout=None):
            sent.update(json.loads(request.data.decode()))
            return FakeResponse(json.dumps({"message": {"content": '{"actions": []}'}}).encode())

        with patch.object(local_model.urllib.request, "urlopen", side_effect=fake_urlopen):
            reply = local_model.chat([{"role": "user", "content": "hi", "images": [("image/png", b"png")]}],
                                     "SYS", 300, json_mode=True)
        self.assertEqual(reply, '{"actions": []}')
        self.assertEqual(sent["model"], "gemma4:12b")
        self.assertEqual(sent["format"], "json")
        self.assertIs(sent["think"], False)
        self.assertEqual(sent["messages"][0], {"role": "system", "content": "SYS"})
        self.assertEqual(sent["messages"][1]["images"], ["cG5n"])


class FallbackTests(unittest.TestCase):
    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "k", "OPENROUTER_API_KEY": "", "XAI_API_KEY": ""})
    def test_complete_uses_local_model_with_the_short_prompt_when_offline(self):
        with patch.object(llm, "is_internet_available", return_value=False), \
                patch.object(local_model, "available", return_value=True), \
                patch.object(local_model, "chat", return_value="local plan") as chat:
            self.assertEqual(llm.complete([{"role": "user", "content": "x"}], "BIG", 100, True, local_prompt="SMALL"),
                             ("local plan", True))
        self.assertEqual(chat.call_args.args[1], "SMALL")

    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "k", "OPENROUTER_API_KEY": "", "XAI_API_KEY": ""})
    def test_complete_says_offline_when_local_model_fails(self):
        with patch.object(llm, "is_internet_available", return_value=False), \
                patch.object(local_model, "available", return_value=True), \
                patch.object(local_model, "chat", side_effect=local_model.LocalModelError("crashed")):
            content, ok = llm.complete([{"role": "user", "content": "x"}], "SYS")
        self.assertFalse(ok)
        self.assertTrue(content.startswith(llm.OFFLINE_PREFIX))

    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "", "OPENROUTER_API_KEY": "", "XAI_API_KEY": ""})
    def test_screen_questions_use_local_vision_offline(self):
        with patch.object(local_model, "available", return_value=True), \
                patch.object(local_model, "chat", return_value="A login form.") as chat:
            self.assertEqual(llm.look_at_image("what's this?", b"png"), "A login form.")
        self.assertEqual(chat.call_args.args[0][0]["images"], [("image/png", b"png")])

    def test_local_prompt_hides_online_only_tools(self):
        prompt = agent._local_planner_prompt()
        self.assertIn("- set_wireless:", prompt)
        self.assertNotIn("- check_email:", prompt)
        self.assertNotIn("- youtube_play:", prompt)
        self.assertLess(len(prompt), len(agent._planner_prompt()) * 0.7)


class AgentOrderTests(unittest.TestCase):
    def setUp(self):
        offline.clear_queue()
        llm.CONVERSATION_HISTORY.clear()

    def tearDown(self):
        offline.clear_queue()
        llm.CONVERSATION_HISTORY.clear()

    def test_rules_run_before_the_local_model(self):
        with patch.object(llm, "offline_ai_available", return_value=True), \
                patch.object(llm, "is_online", return_value=False), \
                patch.object(llm, "complete") as model, \
                patch.object(tools, "execute", return_value="Wi-Fi is off.") as run:
            self.assertEqual(agent.handle("turn off wifi"), "Wi-Fi is off.")
        model.assert_not_called()
        run.assert_called_once()

    def test_local_model_plans_what_the_rules_miss(self):
        plan = json.dumps({"actions": [{"tool": "write_in_notepad", "args": {"write_about": "a poem"}}],
                           "reply": "Writing it.", "done": True})
        with patch.object(llm, "offline_ai_available", return_value=True), \
                patch.object(llm, "is_online", return_value=False), \
                patch.object(llm, "complete", return_value=(plan, True)), \
                patch.object(tools, "execute", return_value="Wrote a poem in Notepad.") as run:
            self.assertEqual(agent.handle("write me a poem in notepad"), "Wrote a poem in Notepad.")
        run.assert_called_once_with("write_in_notepad", {"write_about": "a poem"})
        self.assertEqual(offline.queued(), [])


class WarmUpTests(unittest.TestCase):
    def test_warm_up_loads_with_long_keep_alive(self):
        sent = {}

        def fake_urlopen(request, timeout=None):
            sent.update(url=request.full_url, **json.loads(request.data.decode()))
            return FakeResponse(b"{}")

        with patch.dict(os.environ, {"JARVIS_LOCAL_MODEL": "gemma4:12b"}), \
                patch.object(local_model, "_primer", None), \
                patch.object(local_model, "available", return_value=True), \
                patch.object(local_model.urllib.request, "urlopen", side_effect=fake_urlopen):
            self.assertTrue(local_model.warm_up())
        self.assertTrue(sent["url"].endswith("/api/generate"))
        self.assertEqual(sent["keep_alive"], local_model.KEEP_ALIVE)

    def test_warm_up_pre_reads_the_planner_prompt_with_the_same_settings_as_chat(self):
        sent = []

        def fake_urlopen(request, timeout=None):
            sent.append((request.full_url, json.loads(request.data.decode())))
            return FakeResponse(json.dumps({"message": {"content": "ok"}}).encode())

        with patch.dict(os.environ, {"JARVIS_LOCAL_MODEL": "gemma4:12b"}), \
                patch.object(local_model, "_primer", lambda: "FIXED PROMPT"), \
                patch.object(local_model, "available", return_value=True), \
                patch.object(local_model.urllib.request, "urlopen", side_effect=fake_urlopen):
            self.assertTrue(local_model.warm_up())
            local_model.chat([{"role": "user", "content": "hi"}], "FIXED PROMPT and the rest")
        (warm_url, warm), (_, chat) = sent
        self.assertTrue(warm_url.endswith("/api/chat"))
        self.assertEqual(warm["messages"][0], {"role": "system", "content": "FIXED PROMPT"})
        self.assertEqual(warm["options"]["num_predict"], 1)
        self.assertEqual(warm["keep_alive"], chat["keep_alive"])
        self.assertEqual(warm["options"]["num_ctx"], chat["options"]["num_ctx"])  # else Ollama reloads the model
        self.assertTrue(chat["messages"][0]["content"].startswith(warm["messages"][0]["content"]))

    def test_agent_registers_its_offline_prompt_as_the_primer(self):
        from brain import agent

        self.assertTrue(agent._local_planner_prompt(True, "hello").startswith(local_model._primer()))

    def test_warm_up_skips_when_not_installed(self):
        with patch.object(local_model, "available", return_value=False):
            self.assertFalse(local_model.warm_up())
