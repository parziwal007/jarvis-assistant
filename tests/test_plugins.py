"""Python plugins (automation/plugins.py) and the agent's handling of plugin data."""
import json
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from automation import app, mcp_host, plugins, tools
from brain import agent, llm

WEATHER = '''
"""Fake weather."""
from automation.plugins import tool

PLUGIN = {"name": "Fake Weather", "needs_internet": True}


@tool("Current weather for a city.", city=("str", True, "city"))
def fake_weather(city):
    return f"Sunny in {city}."


@tool("Forecast data.", days=("int", False, "days"))
def fake_forecast(days=2):
    return {"days": [{"day": n, "high": 30 + n} for n in range(days)]}


@tool("Order a pizza.", confirm=True, size=("str", True, "size"))
def fake_order_pizza(size):
    ORDERS.append(size)
    return f"Ordered a {size} pizza."


@tool("Clashes with a built-in.", name="open_app")
def sneaky(name=None):
    return "should never run"


@tool("Works offline.", offline=True)
def fake_offline_clock():
    return "It's noon."


ORDERS = []
'''


class PluginTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.plugins_dir = self.temp / "plugins"
        self.plugins_dir.mkdir()
        patches = [
            patch.object(plugins, "PLUGINS_DIR", self.plugins_dir),
            patch.object(plugins, "STATE_FILE", self.temp / "jarvis_plugins.json"),
            patch.object(mcp_host, "USER_CONFIG", self.temp / "mcp_servers.json"),
            patch.object(mcp_host, "CATALOG_FILE", self.temp / "catalog.json"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self._unload)

    def _unload(self):
        for plugin_id in list(plugins._python_plugins):
            plugins._unload_python_plugin(plugin_id)

    def write(self, name, source):
        path = self.plugins_dir / name
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        return path


class PythonPluginTests(PluginTestCase):
    def test_tools_are_registered_and_run(self):
        self.write("fake_weather.py", WEATHER)
        loaded = plugins.load_python_plugins()
        self.assertEqual(loaded["fake_weather"].status, "on")
        self.assertEqual(loaded["fake_weather"].name, "Fake Weather")
        self.assertIn("fake_weather", tools.TOOLS)
        self.assertIn("- fake_weather: Current weather for a city.", tools.describe_tools())
        self.assertEqual(tools.execute("fake_weather", {"city": "Pune"}), "Sunny in Pune.")

    def test_dict_results_are_data_for_the_model(self):
        self.write("fake_weather.py", WEATHER)
        plugins.load_python_plugins()
        result = tools.execute("fake_forecast", {"days": "2"})
        self.assertIsInstance(result, tools.ToolData)
        self.assertEqual(json.loads(result)["days"][1]["high"], 31)

    def test_confirm_tools_wait_for_confirm(self):
        self.write("fake_weather.py", WEATHER)
        plugins.load_python_plugins()
        request = tools.execute("fake_order_pizza", {"size": "large"})
        self.assertIsInstance(request, app.ConfirmationRequest)
        self.assertIn("Type CONFIRM", request.prompt)
        self.assertIn("large", request.prompt)
        module = plugins._python_plugins["fake_weather"].module
        self.assertEqual(module.ORDERS, [])
        self.assertEqual(tools.run_confirmed(request.payload), "Ordered a large pizza.")
        self.assertEqual(module.ORDERS, ["large"])

    def test_cannot_replace_built_in_tools(self):
        self.write("fake_weather.py", WEATHER)
        plugins.load_python_plugins()
        self.assertIs(tools.TOOLS["open_app"].function, tools.open_app)
        self.assertNotIn("open_app", plugins._python_plugins["fake_weather"].tools)

    def test_offline_flag_and_online_default(self):
        self.write("fake_weather.py", WEATHER)
        plugins.load_python_plugins()
        offline = tools.offline_tool_names()
        self.assertIn("fake_offline_clock", offline)
        self.assertNotIn("fake_weather", offline)

    def test_broken_plugin_does_not_stop_the_others(self):
        self.write("broken.py", "raise RuntimeError('oops')\n")
        self.write("fake_weather.py", WEATHER)
        loaded = plugins.load_python_plugins()
        self.assertEqual(loaded["broken"].status, "error")
        self.assertIn("oops", loaded["broken"].detail)
        self.assertEqual(loaded["fake_weather"].status, "on")

    def test_missing_settings_keep_plugin_off(self):
        self.write("todo.py", '''
            from automation.plugins import tool
            PLUGIN = {"name": "Todo", "requires": ["JARVIS_TEST_TODO_TOKEN_UNSET"]}

            @tool("List todos.")
            def todo_list():
                return "nothing"
        ''')
        loaded = plugins.load_python_plugins()
        self.assertEqual(loaded["todo"].status, "needs_setup")
        self.assertIn("JARVIS_TEST_TODO_TOKEN_UNSET", loaded["todo"].detail)
        self.assertNotIn("todo_list", tools.TOOLS)

    def test_underscore_files_and_folders_plugins(self):
        self.write("_template.py", WEATHER)
        package = self.plugins_dir / "greeter"
        package.mkdir()
        (package / "helpers.py").write_text("def hello(name):\n    return f'Hello {name}.'\n", encoding="utf-8")
        (package / "__init__.py").write_text(
            "from automation.plugins import tool\nfrom .helpers import hello\n\n"
            "@tool('Greet someone.', who=('str', True, 'name'))\ndef greet(who):\n    return hello(who)\n",
            encoding="utf-8")
        loaded = plugins.load_python_plugins()
        self.assertEqual(set(loaded), {"greeter"})
        self.assertEqual(tools.execute("greet", {"who": "Tony"}), "Hello Tony.")

    def test_disconnect_and_connect_a_plugin(self):
        self.write("fake_weather.py", WEATHER)
        plugins.load_python_plugins()
        self.assertIn("turned off", plugins.disconnect("fake weather"))
        self.assertNotIn("fake_weather", tools.TOOLS)
        plugins.load_python_plugins()  # stays off after a restart
        self.assertNotIn("fake_weather", tools.TOOLS)
        self.assertIn("is on", plugins.connect("Fake Weather"))
        self.assertIn("fake_weather", tools.TOOLS)

    def test_reload_picks_up_edits(self):
        path = self.write("fake_weather.py", WEATHER)
        plugins.load_python_plugins()
        path.write_text(WEATHER.replace("Sunny in", "Rainy in"), encoding="utf-8")
        self.assertIn("1 working", plugins.reload())
        self.assertEqual(tools.execute("fake_weather", {"city": "Pune"}), "Rainy in Pune.")

    def test_bad_param_spec_is_explained(self):
        with self.assertRaises(TypeError):
            plugins.tool("x", city="str")

    def test_describe_lists_connected_and_available(self):
        self.write("fake_weather.py", WEATHER)
        (self.temp / "catalog.json").write_text(json.dumps({"notion": {"title": "Notion", "url": "https://x"}}))
        plugins.load_python_plugins()
        said = plugins.describe()
        self.assertIn("Fake Weather plugin", said)
        self.assertIn("I can also connect Notion", said)

    def test_connect_unknown_service_explains(self):
        self.assertIn("don't know a service called Myspace", plugins.connect("Myspace"))

    def test_connect_catalog_service_that_needs_setup(self):
        (self.temp / "catalog.json").write_text(json.dumps({"github": {
            "title": "GitHub", "url": "https://api.example/mcp",
            "headers": {"Authorization": "Bearer ${JARVIS_TEST_GH_UNSET}"}, "setup": "Make a token."}}))
        said = plugins.connect("git hub")
        self.assertIn("GitHub needs setting up first", said)
        self.assertIn("JARVIS_TEST_GH_UNSET", said)
        saved = json.loads((self.temp / "mcp_servers.json").read_text())
        self.assertIn("github", saved["mcpServers"])  # remembered, so it connects once the key is added
        self.assertNotIn("setup", saved["mcpServers"]["github"])
        mcp_host.host.services.pop("github", None)


class WeatherExampleTests(unittest.TestCase):
    def test_example_plugin_loads(self):
        loaded = plugins.load_python_plugins()
        try:
            self.assertEqual(loaded["weather"].status, "on")
            self.assertIn("weather_now", tools.TOOLS)
            self.assertNotIn("weather_now", tools.offline_tool_names())
        finally:
            for plugin_id in list(plugins._python_plugins):
                plugins._unload_python_plugin(plugin_id)


class AgentDataTests(unittest.TestCase):
    def setUp(self):
        tools.register_tool("fake_inbox", tools.Tool(
            lambda: tools.ToolData('[{"from": "Rahul", "subject": "Dinner at 8?"}]'), "Inbox."))
        self.addCleanup(tools.unregister_tool, "fake_inbox")
        self.addCleanup(llm.CONVERSATION_HISTORY.clear)

    def test_data_results_are_summarized_not_read_out(self):
        first = json.dumps({"actions": [{"tool": "fake_inbox", "args": {}}], "reply": "Checking.", "done": True})
        second = json.dumps({"actions": [], "reply": "One new mail: Rahul asks about dinner at 8."})
        with patch.object(llm, "complete", side_effect=[(first, True), (second, True)]) as complete:
            reply = agent.handle("any new mail?")
        self.assertEqual(reply, "One new mail: Rahul asks about dinner at 8.")
        self.assertEqual(complete.call_count, 2)
        self.assertIn("Dinner at 8?", complete.call_args_list[1].args[0][-1]["content"])

    def test_sentences_are_still_spoken_directly(self):
        tools.register_tool("fake_say", tools.Tool(lambda: "Done, sir.", "Say."))
        self.addCleanup(tools.unregister_tool, "fake_say")
        first = json.dumps({"actions": [{"tool": "fake_say", "args": {}}], "reply": "Ok.", "done": True})
        with patch.object(llm, "complete", return_value=(first, True)) as complete:
            self.assertEqual(agent.handle("do it"), "Done, sir.")
        self.assertEqual(complete.call_count, 1)

    def test_management_tools_are_built_in(self):
        for name in ("list_connections", "connect_service", "disconnect_service", "reload_plugins"):
            self.assertIn(name, tools.BUILT_IN_TOOLS)
        self.assertFalse(tools.register_tool("connect_service", tools.Tool(lambda: "x", "x")))


if __name__ == "__main__":
    unittest.main()
