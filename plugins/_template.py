"""One line saying what this plugin connects Jarvis to.

Copy this file to plugins/<your_plugin>.py (no underscore at the start) and say "reload plugins".
Files starting with _ are ignored, so this template itself never loads.
"""
import json
import urllib.request

from automation.plugins import notify, setting, tool

PLUGIN = {
    "name": "My Service",                      # how Jarvis says it
    "description": "What it lets Jarvis do.",
    "requires": ["MY_SERVICE_TOKEN"],          # .env keys it needs; it stays off until they're set
    "needs_internet": True,                    # False lets the offline (local) model use it too
}


def _api(path, data=None):
    request = urllib.request.Request(
        f"https://api.example.com{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": f"Bearer {setting('MY_SERVICE_TOKEN')}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


@tool("List my open items in My Service.")
def my_service_list_items():
    return _api("/items?state=open")  # a dict or list is data: Jarvis summarizes it


@tool("Create an item in My Service.", confirm=True,  # confirm=True: you type CONFIRM before it runs
      title=("str", True, "item title"),
      due=("str", False, "due date, e.g. 2026-12-20"))
def my_service_create_item(title, due=None):
    item = _api("/items", {"title": title, "due": due})
    return f"Created {item.get('title', title)}."  # a short sentence is spoken as is


def on_load():
    """Optional: runs once when the plugin loads (start a timer, warm a cache...)."""


def on_unload():
    """Optional: runs when the plugin is turned off or reloaded. Stop anything on_load started."""
