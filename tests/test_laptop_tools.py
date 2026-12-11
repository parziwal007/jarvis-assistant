import datetime
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from automation import app, system, tools
from brain import routines


class FileToolTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        (self.root / "Desktop").mkdir()
        self.desktop = self.root / "Desktop"
        self.patches = [
            patch.object(tools, "_default_roots", lambda folder=None: [self.desktop]),
            patch.object(tools, "_find_one", side_effect=self._find),
            patch.object(tools, "_protected_paths", return_value={self.desktop.resolve()}),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.folder.cleanup()

    def _find(self, name, kind="any", inside=None):
        for path in self.desktop.rglob("*"):
            if path.stem.lower() == name.lower() or path.name.lower() == name.lower():
                return path
        raise tools.ToolError(f"I couldn't find {name}.")

    def test_rename_keeps_extension(self):
        (self.desktop / "draft.txt").write_text("hi")
        self.assertEqual(tools.execute("rename_item", {"name": "draft", "new_name": "final"}),
                         "Renamed draft.txt to final.txt.")
        self.assertTrue((self.desktop / "final.txt").exists())

    def test_zip_and_unzip_round_trip(self):
        project = self.desktop / "capstone"
        project.mkdir()
        (project / "main.py").write_text("print(1)")
        self.assertIn("capstone.zip", tools.execute("zip_item", {"name": "capstone"}))
        with patch.object(tools, "_set_current_folder"):
            tools.execute("unzip_item", {"name": "capstone.zip"})
        self.assertTrue((self.desktop / "capstone (2)" / "capstone" / "main.py").exists())

    def test_unzip_refuses_path_escape(self):
        evil = self.desktop / "evil.zip"
        with zipfile.ZipFile(evil, "w") as bundle:
            bundle.writestr("../outside.txt", "x")
        with patch.object(tools, "_set_current_folder"):
            with self.assertRaises(tools.ToolError):
                tools.execute("unzip_item", {"name": "evil.zip"})
        self.assertFalse((self.root / "outside.txt").exists())

    def test_recent_files_filters_by_age_and_kind(self):
        new_pdf = self.desktop / "invoice.pdf"
        new_pdf.write_text("x")
        old_pdf = self.desktop / "old.pdf"
        old_pdf.write_text("x")
        long_ago = time.time() - 10 * 86400
        os.utime(old_pdf, (long_ago, long_ago))
        (self.desktop / "notes.txt").write_text("x")
        with patch.object(tools, "_where", return_value="Desktop"):
            result = tools.execute("recent_files", {"days": 1, "kind": "pdfs"})
        self.assertIn("invoice.pdf", result)
        self.assertNotIn("old.pdf", result)
        self.assertNotIn("notes.txt", result)

    def test_search_in_files_skips_env(self):
        (self.desktop / "plan.md").write_text("The launch date is March 3.")
        (self.desktop / ".env").write_text("launch date secret")
        with patch.object(tools, "_where", return_value="Desktop"):
            result = tools.execute("search_in_files", {"text": "launch date"})
        self.assertIn("plan.md", result)
        self.assertNotIn(".env", result)

    def test_empty_recycle_bin_and_clean_temp_need_confirmation(self):
        with patch.object(tools, "_require_windows"):
            request = tools.execute("empty_recycle_bin", {})
        self.assertIsInstance(request, app.ConfirmationRequest)
        self.assertIn("Type CONFIRM", request.prompt)
        with patch.object(tools, "_temp_files", return_value=[Path("a")]):
            self.assertIsInstance(tools.execute("clean_temp_files", {}), app.ConfirmationRequest)

    def test_end_process_refuses_windows_processes(self):
        class Proc:
            def __init__(self, name):
                self.info = {"name": name}
        with patch("psutil.process_iter", return_value=[Proc("explorer.exe"), Proc("chrome.exe")]):
            with self.assertRaises(tools.ToolError):
                tools.execute("end_process", {"name": "explorer"})
            request = tools.execute("end_process", {"name": "chrome"})
        self.assertEqual(request.payload["names"], ["chrome.exe"])


class SystemToolTests(unittest.TestCase):
    def test_top_processes_groups_by_app(self):
        class Proc:
            def __init__(self, name, rss):
                self.info = {"name": name, "memory_info": type("M", (), {"rss": rss})()}
        procs = [Proc("chrome.exe", 1024 ** 3), Proc("chrome.exe", 1024 ** 3), Proc("Code.exe", 1024 ** 3 // 2)]
        with patch("psutil.process_iter", return_value=procs):
            result = system.top_processes("memory", 2)
        self.assertIn("chrome 2.0 GB, Code 0.5 GB", result)

    def test_on_off_parsing(self):
        self.assertTrue(tools._on_off("enable"))
        self.assertFalse(tools._on_off("off"))
        with self.assertRaises(tools.ToolError):
            tools._on_off("maybe")

    def test_windows_only_tools_fail_cleanly_elsewhere(self):
        if os.name == "nt":
            self.skipTest("Windows")
        with self.assertRaises(tools.ToolError):
            tools.execute("set_wireless", {"device": "wifi", "state": "off"})


class RoutineTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"JARVIS_ROUTINES_FILE": str(Path(self.folder.name) / "r.json")})
        self.env.start()
        routines._last_run.clear()

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()

    def test_parse_time_and_days(self):
        self.assertEqual(routines.parse_time("9 am"), "09:00")
        self.assertEqual(routines.parse_time("6:30 pm"), "18:30")
        self.assertEqual(routines.parse_time("12 am"), "00:00")
        self.assertEqual(routines.parse_days("weekdays"), ["mon", "tue", "wed", "thu", "fri"])
        self.assertEqual(routines.parse_days("Monday and Thursday"), ["mon", "thu"])
        with self.assertRaises(ValueError):
            routines.parse_time("noonish")

    def test_add_list_remove(self):
        self.assertEqual(tools.execute("add_routine", {"request": "summarize my mail", "time": "09:00",
                                                       "days": "weekdays"}),
                         "Okay, I'll summarize my mail at 09:00 on weekdays.")
        self.assertIn("1. summarize my mail", tools.execute("list_routines", {}))
        self.assertEqual(tools.execute("remove_routine", {"which": "mail"}), "Removed 1 routine.")
        self.assertIn("don't have any", routines.describe())

    def test_due_runs_once_per_minute_on_matching_days(self):
        routines.add("summarize my mail", "9:00", "weekdays")
        thursday_9 = datetime.datetime(2026, 12, 10, 9, 0, 5)
        saturday_9 = datetime.datetime(2026, 12, 12, 9, 0, 5)
        self.assertEqual(len(routines.due(thursday_9)), 1)
        self.assertEqual(routines.due(thursday_9.replace(second=40)), [])
        self.assertEqual(routines.due(saturday_9), [])
        self.assertEqual(routines.due(thursday_9.replace(minute=1)), [])
