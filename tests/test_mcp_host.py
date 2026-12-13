"""Connected services: Jarvis as an MCP client (automation/mcp_host.py, automation/mcp_auth.py).

The end-to-end tests start real MCP servers from tests/fixtures: one over stdio, and one over HTTP
that needs an OAuth sign-in (its authorization page approves at once, standing in for the user).
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from automation import app, mcp_auth, mcp_host, plugins, tools

FIXTURES = Path(__file__).resolve().parent / "fixtures"

try:
    import mcp  # noqa: F401
    HAVE_MCP = True
except ImportError:
    HAVE_MCP = False


def wait_until(service, done=("connected", "error", "needs_sign_in", "needs_setup", "off"), seconds=30):
    end = time.monotonic() + seconds
    while service.status not in done and time.monotonic() < end:
        time.sleep(0.1)
    return service.status


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class HelperTests(unittest.TestCase):
    def test_tool_names(self):
        self.assertEqual(mcp_host.tool_name("notion", "search"), "notion_search")
        self.assertEqual(mcp_host.tool_name("notion", "notion-fetch"), "notion_fetch")
        self.assertEqual(mcp_host.tool_name("google_calendar", "list events"), "google_calendar_list_events")

    def test_params_from_schema(self):
        params = mcp_host.params_from_schema({
            "type": "object", "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "What to look for"},
                "limit": {"type": ["integer", "null"]},
                "sort": {"type": "string", "enum": ["new", "old"]},
                "filters": {"type": "object"}, "tags": {"type": "array"}, "x": {}}})
        self.assertEqual(params["query"], ("str", True, "What to look for"))
        self.assertEqual(params["limit"][:2], ("int", False))
        self.assertIn("one of: new, old", params["sort"][2])
        self.assertEqual(params["filters"][0], "object")
        self.assertEqual(params["tags"][0], "list")
        self.assertEqual(params["x"][0], "any")

    def test_list_and_object_args_accept_json_text(self):
        self.assertEqual(tools._coerce('["a", "b"]', "list"), ["a", "b"])
        self.assertEqual(tools._coerce("a, b", "list"), ["a", "b"])
        self.assertEqual(tools._coerce('{"k": 1}', "object"), {"k": 1})

    def test_confirmation_rules(self):
        def make(name, read_only=None, destructive=None):
            hints = None
            if read_only is not None or destructive is not None:
                hints = SimpleNamespace(read_only_hint=read_only, destructive_hint=destructive)
            return SimpleNamespace(name=name, annotations=hints)
        self.assertFalse(mcp_host.needs_confirmation({}, make("anything", read_only=True)))
        self.assertTrue(mcp_host.needs_confirmation({}, make("create_page", read_only=False, destructive=False)))
        self.assertTrue(mcp_host.needs_confirmation({}, make("send_email")))
        self.assertFalse(mcp_host.needs_confirmation({}, make("search_pages")))
        self.assertFalse(mcp_host.needs_confirmation({}, make("notion-search")))
        self.assertFalse(mcp_host.needs_confirmation({"auto_approve": ["send_email"]}, make("send_email")))
        self.assertFalse(mcp_host.needs_confirmation({"confirm": "destructive"}, make("create", False, False)))
        self.assertTrue(mcp_host.needs_confirmation({"confirm": "destructive"}, make("delete", False, True)))
        self.assertTrue(mcp_host.needs_confirmation({"confirm": "destructive"}, make("update_thing")))
        self.assertFalse(mcp_host.needs_confirmation({"confirm": "never"}, make("delete_all")))

    def test_find_service_by_title_and_alias(self):
        catalog = {"google_calendar": {"title": "Google Calendar", "aliases": ["gcal", "calendar"]},
                   "github": {"title": "GitHub"}}
        self.assertEqual(mcp_host.find_service("my Google Calendar", catalog), "google_calendar")
        self.assertEqual(mcp_host.find_service("gcal", catalog), "google_calendar")
        self.assertEqual(mcp_host.find_service("Git Hub", catalog), "github")
        self.assertIsNone(mcp_host.find_service("myspace", catalog))

    def test_env_expansion_reports_missing(self):
        missing = set()
        with patch.dict(os.environ, {"JARVIS_TEST_SET": "abc"}):
            value = mcp_host.expand_env({"h": ["Bearer ${JARVIS_TEST_SET}", "${JARVIS_TEST_NOPE}"]}, missing)
        self.assertEqual(value, {"h": ["Bearer abc", ""]})
        self.assertEqual(missing, {"JARVIS_TEST_NOPE"})

    def test_config_accepts_claude_desktop_shape(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mcp_servers.json"
            path.write_text(json.dumps({"mcpServers": {"Notion": {"url": "https://x"}}}))
            with patch.object(mcp_host, "USER_CONFIG", path):
                self.assertEqual(mcp_host.load_config(), {"notion": {"url": "https://x"}})
                mcp_host.save_config({"notion": {"url": "https://y"}})
                self.assertEqual(json.loads(path.read_text())["mcpServers"]["notion"]["url"], "https://y")

    def test_shipped_catalog_is_valid(self):
        catalog = mcp_host.load_catalog()
        for name in ("gmail", "google_calendar", "google_drive", "notion", "github", "slack", "files"):
            self.assertIn(name, catalog)
        for name, entry in catalog.items():
            self.assertTrue(entry.get("url") or entry.get("command"), name)
            self.assertTrue(entry.get("title"), name)

    def test_sign_in_link_gets_configured_scopes(self):
        url = mcp_auth.adjust_authorization_url(
            "https://accounts.example/auth?client_id=a&scope=everything",
            ["https://www.googleapis.com/auth/gmail.readonly"], {"access_type": "offline"})
        self.assertIn("scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fgmail.readonly", url)
        self.assertIn("access_type=offline", url)
        self.assertIn("client_id=a", url)

    def test_start_up_never_signs_in(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(mcp_auth, "TOKENS_FILE", Path(folder) / "tokens.json"):
            service = mcp_host.Host().connect("remote", {"url": "https://mcp.example.com/mcp"}, interactive=False)
        if HAVE_MCP:
            self.assertEqual(service.status, "needs_sign_in")


@unittest.skipUnless(HAVE_MCP, "pip install mcp")
class TokenStoreTests(unittest.TestCase):
    def test_tokens_round_trip_and_forget(self):
        import asyncio

        from mcp.shared.auth import OAuthToken

        with tempfile.TemporaryDirectory() as folder, \
                patch.object(mcp_auth, "TOKENS_FILE", Path(folder) / "tokens.json"):
            store = mcp_auth.TokenStore("notion")
            asyncio.run(store.set_tokens(OAuthToken(access_token="abc", refresh_token="r")))
            self.assertEqual(asyncio.run(store.get_tokens()).access_token, "abc")
            self.assertTrue(mcp_auth.has_tokens("notion"))
            self.assertTrue(mcp_auth.forget("notion"))
            self.assertIsNone(asyncio.run(store.get_tokens()))

    def test_preset_client_for_google(self):
        import asyncio

        store = mcp_auth.TokenStore("gmail", {"client_id": "id.apps", "client_secret": "s3cret"})
        info = asyncio.run(store.get_client_info())
        self.assertEqual(info.client_id, "id.apps")
        self.assertEqual(info.client_secret, "s3cret")
        self.assertEqual(str(info.redirect_uris[0]), mcp_auth.redirect_uri())


@unittest.skipUnless(HAVE_MCP, "pip install mcp")
class StdioServerTests(unittest.TestCase):
    def setUp(self):
        self.host = mcp_host.Host()
        self.addCleanup(self.host.shutdown)
        entry = {"title": "Notes", "command": sys.executable, "args": [str(FIXTURES / "notes_mcp_server.py")],
                 "auto_approve": ["broken"]}
        self.service = self.host.connect("notes", entry, interactive=False)
        self.assertEqual(wait_until(self.service), "connected", self.service.detail)

    def test_tools_join_the_tool_list(self):
        self.assertEqual(set(self.service.tools),
                         {"notes_list_notes", "notes_add_note", "notes_search_notes", "notes_broken"})
        self.assertIn("[Notes] List all notes.", tools.describe_tools())
        self.assertEqual(tools.TOOLS["notes_add_note"].params["text"][:2], ("str", True))
        self.assertNotIn("notes_list_notes", tools.offline_tool_names())

    def test_read_only_tool_runs_and_returns_data(self):
        result = tools.execute("notes_list_notes")
        self.assertIsInstance(result, tools.ToolData)
        self.assertEqual(result, "buy milk")

    def test_changing_tool_needs_confirm(self):
        request = tools.execute("notes_add_note", {"text": "call mom"})
        self.assertIsInstance(request, app.ConfirmationRequest)
        self.assertIn("Notes: add note (text: call mom)", request.prompt)
        self.assertNotIn("call mom", tools.execute("notes_search_notes", {"word": "mom"}))
        self.assertIn("Added note", tools.run_confirmed(request.payload))
        self.assertEqual(tools.execute("notes_search_notes", {"word": "mom"}), "call mom")

    def test_errors_from_the_service_are_reported(self):
        with self.assertRaises(tools.ToolError) as caught:
            tools.execute("notes_broken")
        self.assertIn("Notes said", str(caught.exception))

    def test_disconnect_removes_tools(self):
        self.host.disconnect("notes", wait=True)
        self.assertNotIn("notes_list_notes", tools.TOOLS)

    def test_tool_allow_list(self):
        self.host.disconnect("notes", wait=True)
        entry = {"command": sys.executable, "args": [str(FIXTURES / "notes_mcp_server.py")], "tools": ["list_notes"]}
        service = self.host.connect("notes", entry, interactive=False)
        self.assertEqual(wait_until(service), "connected")
        self.assertEqual(service.tools, ["notes_list_notes"])


@unittest.skipUnless(HAVE_MCP, "pip install mcp")
class MissingProgramTests(unittest.TestCase):
    def test_missing_program_is_explained(self):
        host = mcp_host.Host()
        self.addCleanup(host.shutdown)
        service = host.connect("nothing", {"command": "jarvis-no-such-program-xyz"}, interactive=False)
        self.assertEqual(wait_until(service), "error")
        self.assertIn("wasn't found", service.detail)


@unittest.skipUnless(HAVE_MCP, "pip install mcp")
class OAuthServerTests(unittest.TestCase):
    """Full sign-in: discovery, app registration, PKCE, browser redirect to localhost, token, reconnect."""

    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.server = subprocess.Popen([sys.executable, str(FIXTURES / "oauth_mcp_server.py"), str(cls.port)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + 20
        while time.monotonic() < end:
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.wait(5)

    def setUp(self):
        folder = tempfile.mkdtemp()
        for item in (patch.object(mcp_auth, "TOKENS_FILE", Path(folder) / "tokens.json"),
                     patch.dict(os.environ, {"JARVIS_OAUTH_PORT": str(free_port())})):
            item.start()
            self.addCleanup(item.stop)
        self.opened = []

        def browser(url):  # the "user" approves at once
            self.opened.append(url)
            threading.Thread(target=lambda: urllib.request.urlopen(url, timeout=10).read(), daemon=True).start()
            return True
        browser_patch = patch.object(mcp_auth.webbrowser, "open", browser)
        browser_patch.start()
        self.addCleanup(browser_patch.stop)
        self.host = mcp_host.Host()
        self.said = []
        self.host.notify = self.said.append
        self.addCleanup(self.host.shutdown)
        self.entry = {"title": "Secure notes", "url": f"http://127.0.0.1:{self.port}/mcp"}

    def test_sign_in_then_reconnect_silently(self):
        service = self.host.connect("secure", self.entry, interactive=True)
        self.assertEqual(wait_until(service), "connected", service.detail)
        self.assertEqual(len(self.opened), 1)
        self.assertIn("redirect_uri=http%3A%2F%2Flocalhost", self.opened[0])
        self.assertIn("code_challenge_method=S256", self.opened[0])
        self.assertIn("I've opened your browser to sign in to Secure notes.", self.said)
        self.assertEqual(tools.execute("secure_read_secret"), "the cake is in the fridge")
        self.assertTrue(mcp_auth.has_tokens("secure"))

        self.host.disconnect("secure", wait=True)
        self.assertNotIn("secure_read_secret", tools.TOOLS)
        again = self.host.connect("secure", self.entry, interactive=False)
        self.assertEqual(wait_until(again), "connected", again.detail)
        self.assertEqual(len(self.opened), 1)  # saved sign-in, no browser

    def test_without_saved_sign_in_start_up_waits_for_the_user(self):
        service = self.host.connect("secure", self.entry, interactive=False)
        self.assertEqual(service.status, "needs_sign_in")
        self.assertEqual(self.opened, [])


if __name__ == "__main__":
    unittest.main()
