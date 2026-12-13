"""Plugins: your own tools for Jarvis, and connections to outside services.

Two kinds, both managed from here:

1. Python plugins. Drop a .py file (or a folder with __init__.py) into plugins/. Every function
   decorated with @tool becomes a tool the planner can call. See plugins/README.md and
   plugins/weather.py:

       from automation.plugins import tool

       @tool("Say the current weather for a city.", city=("str", True, "city name"))
       def weather_now(city):
           return f"It's sunny in {city}."

2. Connected services (MCP servers), the same standard Claude's connectors use. They live in
   mcp_servers.json; automation/mcp_host.py connects them.

Say "what can you connect to", "connect Notion", "disconnect Gmail" or "reload plugins".
Tools marked confirm=True (and every service tool that can change something) wait for you to
type CONFIRM, like every other risky action in Jarvis.
"""
import importlib.util
import json
import os
import sys
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from automation import mcp_host, tools

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLUGINS_DIR = PROJECT_ROOT / "plugins"
STATE_FILE = PROJECT_ROOT / "jarvis_plugins.json"  # {"disabled": ["weather"]}
CONFIRM_KIND = "plugin_call"

_lock = threading.RLock()
_started = False


@dataclass
class PythonPlugin:
    id: str
    name: str
    description: str = ""
    path: Path = None
    status: str = "off"  # on, off (disabled), needs_setup, error
    detail: str = ""
    tools: list = field(default_factory=list)
    module: object = None


_python_plugins = {}  # id -> PythonPlugin


# ---------------------------------------------------------------------------
# The API plugins use
# ---------------------------------------------------------------------------
def tool(description, name=None, confirm=False, offline=False, **params):
    """Marks a function in a plugin as a Jarvis tool.

    description: one sentence telling the planner what it does and when to use it.
    params: arg=(kind, required, hint); kind is str, int, number, bool, list, object or any.
    confirm=True: the user must type CONFIRM before it runs (use it for anything that sends,
        deletes, buys or changes something outside the laptop).
    offline=True: it works without internet, so the local model may use it too.

    Return a short sentence to speak, or a dict/list/long text: that is treated as data, and
    Jarvis summarizes it in its own words.
    """
    for arg, spec in params.items():
        if not (isinstance(spec, tuple) and len(spec) == 3):
            raise TypeError(f"@tool param {arg} should be (kind, required, hint), e.g. ('str', True, 'city name')")

    def mark(function):
        function.jarvis_tool = {"name": name or function.__name__, "description": description,
                                "params": params, "confirm": confirm, "offline": offline}
        return function
    return mark


def setting(key, default=None):
    """A value from .env (or the environment), e.g. setting("TODOIST_TOKEN")."""
    value = os.getenv(key)
    return value if value not in (None, "") else default


def notify(sentence):
    """Shows and speaks a message later, e.g. when a plugin's background check finds something."""
    if tools._notifier:
        tools._notifier(sentence)
    else:
        print(f"[Plugin] {sentence}")


# ---------------------------------------------------------------------------
# Confirmation for tools that change things
# ---------------------------------------------------------------------------
_confirmable = {}  # tool name -> (Tool, label)


def guarded(name, entry, label):
    """Wraps a Tool so that calling it asks the user to type CONFIRM before the real call runs."""
    _confirmable[name] = (entry, label)

    def ask(**args):
        shown = ", ".join(f"{key}: {_short(value)}" for key, value in args.items()) or "no details"
        return tools.ask_to_confirm(CONFIRM_KIND, label, f"{label} ({shown}).", tool=name, args=args)

    return tools.Tool(ask, entry.description, entry.params)


def _short(value, limit=80):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


@tools.confirmed_action(CONFIRM_KIND)
def _run_confirmed_call(payload):
    found = _confirmable.get(payload.get("tool"))
    if found is None:
        return "That plugin isn't loaded any more, so I didn't run it."
    entry, label = found
    try:
        outcome = entry.function(**(payload.get("args") or {}))
    except tools.ToolError as exc:
        return str(exc)
    except Exception as exc:
        return f"{label} failed: {exc}"
    text = " ".join(str(outcome or "").split())
    if isinstance(outcome, tools.ToolData) or len(text) > 240:
        return "Done. " + (text[:200].rsplit(" ", 1)[0] + "..." if len(text) > 200 else text)
    return text or "Done."


# ---------------------------------------------------------------------------
# Python plugins
# ---------------------------------------------------------------------------
def _state():
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(data):
    with open(STATE_FILE, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


def _disabled():
    return {str(x).lower() for x in _state().get("disabled", [])}


def _set_disabled(plugin_id, disabled):
    data = _state()
    current = {str(x).lower() for x in data.get("disabled", [])}
    current = current | {plugin_id} if disabled else current - {plugin_id}
    data["disabled"] = sorted(current)
    _save_state(data)


def _plugin_files():
    if not PLUGINS_DIR.is_dir():
        return []
    found = []
    for path in sorted(PLUGINS_DIR.iterdir()):
        if path.name.startswith(("_", ".")):
            continue
        if path.is_file() and path.suffix == ".py":
            found.append((path.stem.lower(), path))
        elif path.is_dir() and (path / "__init__.py").is_file():
            found.append((path.name.lower(), path / "__init__.py"))
    return found


def _wrap(function, spec):
    def run(**args):
        outcome = function(**args)
        if isinstance(outcome, (dict, list, tuple)):
            return tools.ToolData(json.dumps(outcome, ensure_ascii=False, default=str))
        if isinstance(outcome, str) and not isinstance(outcome, tools.ToolData) and len(outcome) > 400:
            return tools.ToolData(outcome)
        return outcome
    return run


def _load_python_plugin(plugin_id, path):
    plugin = PythonPlugin(plugin_id, plugin_id.replace("_", " ").title(), path=path)
    _python_plugins[plugin_id] = plugin
    if plugin_id in _disabled():
        plugin.status, plugin.detail = "off", "turned off"
        return plugin
    module_name = f"jarvis_plugin_{plugin_id}"
    try:
        spec = importlib.util.spec_from_file_location(
            module_name, path, submodule_search_locations=[str(path.parent)] if path.name == "__init__.py" else None)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        keep = sys.dont_write_bytecode
        sys.dont_write_bytecode = True  # no cached copies, so "reload plugins" always sees your latest edit
        try:
            spec.loader.exec_module(module)
        finally:
            sys.dont_write_bytecode = keep
    except Exception as exc:
        sys.modules.pop(module_name, None)
        plugin.status, plugin.detail = "error", f"{type(exc).__name__}: {exc}"
        print(f"[Plugins] {plugin_id} failed to load:\n{traceback.format_exc()}")
        return plugin
    info = getattr(module, "PLUGIN", {}) or {}
    plugin.module = module
    plugin.name = info.get("name") or plugin.name
    plugin.description = info.get("description") or (module.__doc__ or "").strip().split("\n")[0]
    missing = [key for key in info.get("requires", []) if not setting(key)]
    if missing:
        plugin.status, plugin.detail = "needs_setup", "add " + ", ".join(missing) + " to the .env file"
        return plugin
    for attribute in vars(module).values():
        spec = getattr(attribute, "jarvis_tool", None)
        if not callable(attribute) or not isinstance(spec, dict):
            continue
        name = spec["name"]
        entry = tools.Tool(_wrap(attribute, spec), spec["description"], dict(spec["params"]))
        if spec["confirm"]:
            entry = guarded(name, entry, f"{plugin.name}: {name.replace('_', ' ')}")
        online_only = bool(info.get("needs_internet", True)) and not spec["offline"]
        if tools.register_tool(name, entry, online_only=online_only):
            plugin.tools.append(name)
        else:
            print(f"[Plugins] {plugin_id}: skipped {name}, a built-in tool already has that name.")
    setup = getattr(module, "on_load", None)
    if callable(setup):
        try:
            setup()
        except Exception as exc:
            print(f"[Plugins] {plugin_id}: on_load failed: {exc}")
    plugin.status = "on"
    print(f"[Plugins] Loaded {plugin.name} ({len(plugin.tools)} tools).")
    return plugin


def _unload_python_plugin(plugin_id):
    plugin = _python_plugins.pop(plugin_id, None)
    if plugin is None:
        return
    for name in plugin.tools:
        tools.unregister_tool(name)
        _confirmable.pop(name, None)
    unload = getattr(plugin.module, "on_unload", None)
    if callable(unload):
        try:
            unload()
        except Exception:
            pass
    sys.modules.pop(f"jarvis_plugin_{plugin_id}", None)


def load_python_plugins():
    with _lock:
        for plugin_id in list(_python_plugins):
            _unload_python_plugin(plugin_id)
        for plugin_id, path in _plugin_files():
            _load_python_plugin(plugin_id, path)
    return dict(_python_plugins)


# ---------------------------------------------------------------------------
# Starting and stopping
# ---------------------------------------------------------------------------
def start(notifier=None):
    """Loads Python plugins and connects services in mcp_servers.json in the background."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    mcp_host.host.notify = notifier or notify
    try:
        load_python_plugins()
    except Exception as exc:
        print(f"[Plugins] Could not load plugins: {exc}")
    try:
        mcp_host.host.start()
    except Exception as exc:
        print(f"[Connections] Could not start connected services: {exc}")


def shutdown():
    """Closes connections and stops local MCP servers. Safe to call more than once."""
    try:
        mcp_host.host.shutdown()
    except Exception:
        pass
    for plugin_id in list(_python_plugins):
        _unload_python_plugin(plugin_id)


# ---------------------------------------------------------------------------
# Voice commands
# ---------------------------------------------------------------------------
_STATUS_WORDS = {
    "connected": "connected", "on": "on", "connecting": "connecting", "signing_in": "waiting for you to sign in",
    "needs_sign_in": "needs you to sign in", "needs_setup": "needs setting up", "error": "not working",
    "off": "off",
}


def describe():
    """Spoken summary: what's connected, what isn't working, and what can be connected."""
    lines = []
    active, problems = [], []
    for plugin in _python_plugins.values():
        if plugin.status == "on":
            active.append(f"{plugin.name} plugin ({len(plugin.tools)} tools)")
        elif plugin.status != "off":
            problems.append(f"{plugin.name} plugin {_STATUS_WORDS[plugin.status]}: {plugin.detail}")
    for service in mcp_host.host.services.values():
        if service.status == "connected":
            active.append(f"{service.title} ({len(service.tools)} tools)")
        elif service.status != "off":
            problems.append(f"{service.title} {_STATUS_WORDS.get(service.status, service.status)}"
                            + (f": {service.detail.rstrip('.?!')}" if service.detail else ""))
    lines.append("Connected: " + ", ".join(active) + "." if active else "Nothing is connected yet.")
    if problems:
        lines.append("Problems: " + "; ".join(problems) + ".")
    configured = set(mcp_host.load_config()) | set(mcp_host.host.services)
    available = [entry.get("title") or name for name, entry in mcp_host.load_catalog().items()
                 if name not in configured]
    if available:
        lines.append("I can also connect " + ", ".join(available) + ".")
    off = [p.name for p in _python_plugins.values() if p.status == "off"]
    if off:
        lines.append("Turned-off plugins: " + ", ".join(off) + ".")
    return tools.ToolData(" ".join(lines))


def _python_plugin_named(name):
    wanted = mcp_host._words(name)
    for plugin_id, plugin in _python_plugins.items():
        if wanted in {mcp_host._words(plugin_id), mcp_host._words(plugin.name)}:
            return plugin_id
    for plugin_id, _ in _plugin_files():
        if wanted == mcp_host._words(plugin_id):
            return plugin_id
    return None


def connect(name):
    """'connect Notion': turns on a plugin, or adds a service from the catalog and signs in."""
    plugin_id = _python_plugin_named(name)
    if plugin_id:
        _set_disabled(plugin_id, False)
        path = dict(_plugin_files()).get(plugin_id)
        with _lock:
            _unload_python_plugin(plugin_id)
            plugin = _load_python_plugin(plugin_id, path)
        if plugin.status == "on":
            return f"The {plugin.name} plugin is on, with {len(plugin.tools)} tools."
        return f"The {plugin.name} plugin {_STATUS_WORDS[plugin.status]}: {plugin.detail}."

    config = mcp_host.load_config()
    catalog = mcp_host.load_catalog()
    service_name = mcp_host.find_service(name, config, catalog)
    if service_name is None:
        return (f"I don't know a service called {name}. Say 'what can you connect to' for the list, or add it "
                "to mcp_servers.json; plugins/README.md explains how.")
    entry = config.get(service_name)
    if entry is None:
        entry = {k: v for k, v in catalog[service_name].items() if k not in ("aliases", "setup")}
        config[service_name] = entry
    entry.pop("disabled", None)
    mcp_host.save_config(config)
    service = mcp_host.host.connect(service_name, entry, interactive=True)
    title = service.title
    if service.status == "needs_setup":
        setup = catalog.get(service_name, {}).get("setup")
        return f"{title} needs setting up first: {service.detail}." + (f" {setup}" if setup else "")
    if service.status == "error":
        return f"I couldn't connect {title}: {service.detail}."
    return (f"Connecting {title}. If it needs you to sign in, I'll open your browser. "
            "I'll tell you when it's ready.")


def disconnect(name, forget_login=False):
    plugin_id = _python_plugin_named(name)
    if plugin_id:
        _set_disabled(plugin_id, True)
        plugin_name = _python_plugins[plugin_id].name if plugin_id in _python_plugins else plugin_id
        with _lock:
            _unload_python_plugin(plugin_id)
            _python_plugins[plugin_id] = PythonPlugin(plugin_id, plugin_name, status="off", detail="turned off")
        return f"I've turned off the {plugin_name} plugin."
    config = mcp_host.load_config()
    service_name = mcp_host.find_service(name, config, {n: s.entry for n, s in mcp_host.host.services.items()})
    if service_name is None:
        return f"{name} isn't connected."
    title = config.get(service_name, {}).get("title") or service_name.title()
    mcp_host.host.disconnect(service_name)
    if service_name in config:
        config[service_name]["disabled"] = True
        mcp_host.save_config(config)
    forgot = mcp_auth_forget(service_name) if forget_login else False
    return f"I've disconnected {title}" + (" and forgotten its sign-in." if forgot else ".")


def mcp_auth_forget(service_name):
    from automation import mcp_auth

    return mcp_auth.forget(service_name)


def reload():
    with _lock:
        loaded = load_python_plugins()
    working = [p for p in loaded.values() if p.status == "on"]
    broken = [p for p in loaded.values() if p.status in ("error", "needs_setup")]
    sentence = f"Reloaded plugins: {len(working)} working"
    if broken:
        sentence += ", and " + "; ".join(f"{p.name} {_STATUS_WORDS[p.status]}: {p.detail}" for p in broken)
    return sentence + "."
