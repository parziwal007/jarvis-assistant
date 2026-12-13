"""Connected services: Jarvis as an MCP client, like Claude's connectors.

MCP (Model Context Protocol) is the open standard Claude uses to connect to outside apps. Any MCP
server works here: remote ones on the web (Notion, Linear, GitHub, Gmail, Google Calendar...) that
you sign in to in the browser, and local ones that run as a program on this laptop (files,
browser automation...). Each server's tools are added to Jarvis's tool list while it is connected,
named <service>_<tool> (for example notion_search), so the planner uses them like any other tool.

Your services live in mcp_servers.json (same shape as Claude Desktop's config, plus a few extras).
plugins/mcp_catalog.json lists ready-made entries; "connect Notion" copies one in and signs in.

Safety: a tool that the service marks read-only runs straight away. Anything that can change
something (send, create, delete...) asks you to type CONFIRM first, unless you list it under
"auto_approve" for that service.
"""
import asyncio
import concurrent.futures
import copy
import json
import os
import re
import threading
from contextlib import AsyncExitStack
from pathlib import Path

from automation import mcp_auth

PROJECT_ROOT = Path(__file__).resolve().parents[1]
USER_CONFIG = PROJECT_ROOT / "mcp_servers.json"
CATALOG_FILE = PROJECT_ROOT / "plugins" / "mcp_catalog.json"

CONNECT_TIMEOUT_SECONDS = 90  # first run of an npx/uvx server downloads it, so be patient
CALL_TIMEOUT_SECONDS = 60
MAX_TOOLS_PER_SERVICE = 40  # keeps the planner prompt small; pick tools with "tools" in mcp_servers.json
DESCRIPTION_CHARS = 220
READ_ONLY_PREFIXES = ("get", "list", "search", "read", "fetch", "find", "query", "lookup", "describe", "view",
                      "show", "check", "count", "retrieve", "browse")

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


# ---------------------------------------------------------------------------
# Config files
# ---------------------------------------------------------------------------
def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, type(default)) else default
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        print(f"[Connections] {path.name} could not be read: {exc}")
        return default


def load_config():
    """Your services: {"name": entry}. Accepts Claude Desktop's {"mcpServers": {...}} shape."""
    data = _read_json(USER_CONFIG, {})
    servers = data.get("mcpServers", data.get("servers", {}))
    return {str(name).lower(): entry for name, entry in servers.items() if isinstance(entry, dict)}


def save_config(servers):
    data = _read_json(USER_CONFIG, {})
    data["mcpServers"] = servers
    data.pop("servers", None)
    with open(USER_CONFIG, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


def load_catalog():
    data = _read_json(CATALOG_FILE, {})
    servers = data.get("mcpServers", data)
    return {str(name).lower(): entry for name, entry in servers.items()
            if isinstance(entry, dict) and not str(name).startswith("_")}


def _words(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def find_service(spoken, *sources):
    """Matches 'google calendar', 'Calendar' or 'gcal' to a service name in the given dicts."""
    wanted = _words(spoken)
    for prefix in ("my ", "the "):
        wanted = wanted[len(prefix):] if wanted.startswith(prefix) else wanted
    for suffix in (" account", " app", " server", " connector", " plugin"):
        wanted = wanted[:-len(suffix)] if wanted.endswith(suffix) else wanted
    for source in sources:
        for name, entry in source.items():
            names = {_words(name), _words(entry.get("title", ""))} | {_words(a) for a in entry.get("aliases", [])}
            if wanted in names or wanted.replace(" ", "") in {n.replace(" ", "") for n in names}:
                return name
    return None


def expand_env(value, missing):
    """Replaces ${NAME} with the value from .env / the environment; records names that are unset."""
    if isinstance(value, str):
        def swap(match):
            found = os.getenv(match.group(1), "").strip()
            if not found:
                missing.add(match.group(1))
            return found
        return _ENV_REF.sub(swap, value)
    if isinstance(value, list):
        return [expand_env(item, missing) for item in value]
    if isinstance(value, dict):
        return {key: expand_env(item, missing) for key, item in value.items()}
    return value


def tool_name(service, tool):
    clean = re.sub(r"[^a-z0-9]+", "_", str(tool).lower()).strip("_")
    prefix = re.sub(r"[^a-z0-9]+", "_", service.lower()).strip("_")
    name = clean if clean.startswith(prefix + "_") else f"{prefix}_{clean}"
    return name[:64]


_JSON_KINDS = {"string": "str", "integer": "int", "number": "number", "boolean": "bool",
               "array": "list", "object": "object"}


def params_from_schema(schema):
    """JSON Schema of an MCP tool -> Jarvis's {arg: (kind, required, hint)}."""
    schema = schema or {}
    required = set(schema.get("required") or [])
    params = {}
    for arg, spec in (schema.get("properties") or {}).items():
        spec = spec if isinstance(spec, dict) else {}
        kind = spec.get("type")
        if isinstance(kind, list):
            kind = next((k for k in kind if k != "null"), None)
        hint = " ".join(str(spec.get("description") or spec.get("title") or arg).split())[:140]
        if spec.get("enum"):
            hint += " (one of: " + ", ".join(str(v) for v in spec["enum"][:8]) + ")"
        params[arg] = (_JSON_KINDS.get(kind, "any"), arg in required, hint)
    return params


def short_description(text):
    text = " ".join(str(text or "").split())
    if len(text) <= DESCRIPTION_CHARS:
        return text
    cut = text[:DESCRIPTION_CHARS]
    end = cut.rfind(". ")
    return cut[:end + 1] if end > 60 else cut.rsplit(" ", 1)[0] + "..."


def needs_confirmation(entry, tool):
    """Whether calling this tool waits for a typed CONFIRM. Read-only tools never do."""
    mode = str(entry.get("confirm", "writes")).lower()
    if tool.name in (entry.get("auto_approve") or []) or mode == "never":
        return False
    hints = tool.annotations
    read_only = getattr(hints, "read_only_hint", None) if hints else None
    if read_only is None and (hints is None or getattr(hints, "destructive_hint", None) is None):
        # The service didn't say: trust the usual naming (search_..., list_..., get_...).
        first = re.split(r"[^a-z]+", tool.name.lower().replace("-", "_"))
        first = [word for word in first if word]
        read_only = bool(first) and (first[0] in READ_ONLY_PREFIXES or
                                     (len(first) > 1 and first[1] in READ_ONLY_PREFIXES))
    if read_only:
        return False
    if mode == "destructive":
        return getattr(hints, "destructive_hint", None) is not False  # MCP's default is destructive
    return True


def result_text(result):
    parts = []
    for block in result.content or []:
        kind = getattr(block, "type", None)
        if kind == "text":
            parts.append(block.text)
        elif kind == "resource":
            resource = block.resource
            parts.append(getattr(resource, "text", None) or f"[file {getattr(resource, 'uri', '')}]")
        elif kind == "resource_link":
            parts.append(f"[{block.name}: {block.uri}]")
        elif kind in ("image", "audio"):
            parts.append(f"[{kind}]")
    if not any(part.strip() for part in parts) and getattr(result, "structured_content", None):
        parts = [json.dumps(result.structured_content, ensure_ascii=False)]
    return "\n".join(parts).strip()


def _flatten(exc):
    # Exception groups (Python 3.11+, or the exceptiongroup backport on 3.10) hold the real errors.
    if isinstance(getattr(exc, "exceptions", None), (list, tuple)):
        for inner in exc.exceptions:
            yield from _flatten(inner)
    else:
        yield exc
        if exc.__cause__ is not None:
            yield from _flatten(exc.__cause__)


def _explain(exc):
    errors = list(_flatten(exc))
    for error in errors:
        if isinstance(error, mcp_auth.SignInNeeded):
            return "needs_sign_in", "needs you to sign in again"
    for error in errors:
        if isinstance(error, FileNotFoundError):
            return "error", f"its program wasn't found ({error.filename or error}); is it installed?"
    error = next((e for e in errors if not isinstance(e, asyncio.CancelledError)), errors[0] if errors else exc)
    message = str(error).strip() or type(error).__name__
    return "error", message[:200]


# ---------------------------------------------------------------------------
# The connection manager
# ---------------------------------------------------------------------------
class Service:
    def __init__(self, name, entry):
        self.name = name
        self.entry = entry
        self.title = entry.get("title") or name.replace("_", " ").title()
        self.status = "off"
        self.detail = ""
        self.client = None
        self.tools = []  # Jarvis tool names
        self.tool_count = 0
        self.task = None
        self.stop = None
        self.signing_in = False
        self.stopping = False


class Host:
    def __init__(self):
        self.services = {}
        self.loop = None
        self.thread = None
        self.notify = None  # callback(sentence) for results that arrive later
        self._lock = threading.RLock()

    # -- event loop on its own thread -------------------------------------
    def _ensure_loop(self):
        with self._lock:
            if self.loop is not None:
                return self.loop
            ready = threading.Event()

            def run():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self.loop = loop
                ready.set()
                loop.run_forever()

            self.thread = threading.Thread(target=run, name="jarvis-connections", daemon=True)
            self.thread.start()
            ready.wait()
            return self.loop

    def _say(self, sentence):
        print(f"[Connections] {sentence}")
        if self.notify:
            try:
                self.notify(sentence)
            except Exception:
                pass

    # -- connecting -------------------------------------------------------
    def start(self):
        """Connects every service in mcp_servers.json that isn't disabled. Never opens a browser."""
        for name, entry in load_config().items():
            if not entry.get("disabled"):
                self.connect(name, entry, interactive=False)

    def connect(self, name, entry, interactive=True, announce=False):
        """Starts connecting in the background. Returns the Service (status 'connecting' or a problem)."""
        try:
            import mcp  # noqa: F401
        except ImportError:
            service = Service(name, entry)
            service.status, service.detail = "error", "the mcp package isn't installed (pip install -r requirements.txt)"
            self.services[name] = service
            return service
        self.disconnect(name, wait=True)
        service = Service(name, entry)
        missing = set()
        resolved = expand_env(copy.deepcopy(entry), missing)
        if missing:
            service.status = "needs_setup"
            service.detail = "add " + ", ".join(sorted(missing)) + " to the .env file"
            self.services[name] = service
            return service
        if not resolved.get("url") and not resolved.get("command"):
            service.status, service.detail = "error", "its entry has neither a url nor a command"
            self.services[name] = service
            return service
        if (not interactive and resolved.get("url") and _uses_oauth(resolved)
                and not mcp_auth.has_tokens(name)):
            service.status, service.detail = "needs_sign_in", "isn't signed in yet"
            self.services[name] = service
            return service
        service.status = "connecting"
        self.services[name] = service
        loop = self._ensure_loop()
        asyncio.run_coroutine_threadsafe(self._start_task(service, resolved, interactive, announce), loop)
        return service

    async def _start_task(self, service, resolved, interactive, announce):
        service.stop = asyncio.Event()
        service.task = asyncio.ensure_future(self._run(service, resolved, interactive, announce))
        timeout = float(resolved.get("connect_timeout") or CONNECT_TIMEOUT_SECONDS)
        waited = 0.0
        while not service.task.done() and service.status != "connected":
            await asyncio.sleep(0.5)
            if not service.signing_in:
                waited += 0.5
            if waited >= timeout:
                service.detail = f"didn't answer within {int(timeout)} seconds"
                service.task.cancel()
                break

    async def _open(self, stack, service, resolved, interactive):
        from mcp import Client
        from mcp.client.stdio import StdioServerParameters
        from mcp_types import Implementation

        info = Implementation(name="jarvis", title="Jarvis desktop assistant", version="1.0")
        if resolved.get("command"):
            params = StdioServerParameters(
                command=resolved["command"],
                args=[str(arg) for arg in resolved.get("args") or []],
                env={str(k): str(v) for k, v in (resolved.get("env") or {}).items()} or None,
                cwd=resolved.get("cwd") or None,
            )
            return await stack.enter_async_context(Client(params, client_info=info))

        url = resolved["url"]
        headers = {str(k): str(v) for k, v in (resolved.get("headers") or {}).items()}
        auth = None
        if _uses_oauth(resolved):
            def browser_opened():
                service.signing_in = True
                service.status = "signing_in"
                self._say(f"I've opened your browser to sign in to {service.title}.")
            auth = mcp_auth.make_oauth(service.name, url, resolved.get("oauth"), interactive, browser_opened)
        if str(resolved.get("transport", "")).lower() == "sse":
            from mcp.client.sse import sse_client

            transport = sse_client(url, headers=headers or None, auth=auth)
        else:
            from mcp.client.streamable_http import streamable_http_client
            from mcp.shared._httpx_utils import create_mcp_http_client

            http = await stack.enter_async_context(create_mcp_http_client(headers=headers or None, auth=auth))
            transport = streamable_http_client(url, http_client=http)
        return await stack.enter_async_context(Client(transport, client_info=info))

    async def _run(self, service, resolved, interactive, announce):
        try:
            async with AsyncExitStack() as stack:
                client = await self._open(stack, service, resolved, interactive)
                listed, cursor = [], None
                while True:
                    page = await client.list_tools(cursor=cursor)
                    listed.extend(page.tools)
                    cursor = getattr(page, "next_cursor", None)
                    if not cursor or len(listed) > 500:
                        break
                service.client = client
                self._register_tools(service, resolved, listed)
                service.status, service.detail, service.signing_in = "connected", "", False
                if interactive or announce:
                    self._say(f"{service.title} is connected. I can use {len(service.tools)} of its tools now.")
                else:
                    print(f"[Connections] {service.title} connected ({len(service.tools)} tools).")
                await service.stop.wait()
        except asyncio.CancelledError:
            if not service.stopping:
                service.status = "error"
                service.detail = service.detail or "the connection was stopped"
        except BaseException as exc:  # noqa: BLE001 - report every failure, never crash Jarvis
            if not service.stopping:
                service.status, service.detail = _explain(exc)
        finally:
            self._unregister_tools(service)
            service.client = None
            if service.stopping:
                service.status, service.detail = "off", ""
            elif service.status not in ("off",):
                was = service.detail
                if interactive or announce:
                    self._say(f"I couldn't connect {service.title}: {was}.")
                else:
                    print(f"[Connections] {service.title}: {service.status} ({was})")

    def _register_tools(self, service, resolved, listed):
        from automation import plugins, tools

        allow = {str(t) for t in resolved.get("tools") or []}
        block = {str(t) for t in resolved.get("exclude_tools") or []}
        chosen = [t for t in listed if (not allow or t.name in allow) and t.name not in block]
        service.tool_count = len(listed)
        if len(chosen) > MAX_TOOLS_PER_SERVICE and not allow:
            print(f"[Connections] {service.title} has {len(chosen)} tools; using the first "
                  f"{MAX_TOOLS_PER_SERVICE}. List the ones you want under \"tools\" in mcp_servers.json.")
            chosen = chosen[:MAX_TOOLS_PER_SERVICE]
        offline = bool(resolved.get("offline"))
        for tool in chosen:
            name = tool_name(service.name, tool.name)
            description = short_description(tool.description or tool.title or tool.name)
            description = f"[{service.title}] {description}"

            def call(_tool=tool.name, **args):
                return self.call_tool(service.name, _tool, args)

            entry = tools.Tool(call, description, params_from_schema(tool.input_schema))
            if needs_confirmation(resolved, tool):
                entry = plugins.guarded(name, entry, f"{service.title}: {tool.title or tool.name.replace('_', ' ')}")
            if tools.register_tool(name, entry, online_only=not offline):
                service.tools.append(name)
            else:
                print(f"[Connections] Skipped {name}: a built-in tool already has that name.")

    def _unregister_tools(self, service):
        from automation import tools

        for name in service.tools:
            tools.unregister_tool(name)
        service.tools = []

    # -- using ------------------------------------------------------------
    def call_tool(self, name, tool, args):
        from automation import tools

        service = self.services.get(name)
        if service is None or service.client is None:
            raise tools.ToolError(f"{name} isn't connected right now. Say 'connect {name}' to try again.")
        timeout = float(service.entry.get("timeout") or CALL_TIMEOUT_SECONDS)
        future = asyncio.run_coroutine_threadsafe(service.client.call_tool(tool, args or {}), self.loop)
        try:
            result = future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise tools.ToolError(f"{service.title} took longer than {int(timeout)} seconds to answer.")
        except Exception as exc:
            raise tools.ToolError(f"{service.title} failed: {_explain(exc)[1]}") from exc
        text = result_text(result)
        if getattr(result, "is_error", False):
            raise tools.ToolError(f"{service.title} said: {text[:300] or 'it failed'}")
        return tools.ToolData(text or "Done; the service returned nothing.")

    # -- stopping ---------------------------------------------------------
    def disconnect(self, name, wait=False):
        service = self.services.pop(name, None)
        if service is None or self.loop is None or service.task is None:
            return service
        service.stopping = True

        def stop():
            if service.stop is not None:
                service.stop.set()
        self.loop.call_soon_threadsafe(stop)
        if wait:
            self._wait_for(service, 5)
        return service

    def _wait_for(self, service, seconds):
        async def done():
            if service.task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(service.task), seconds)
                except (asyncio.TimeoutError, Exception, asyncio.CancelledError):
                    service.task.cancel()
        try:
            asyncio.run_coroutine_threadsafe(done(), self.loop).result(seconds + 2)
        except Exception:
            pass

    def shutdown(self, seconds=4):
        """Closes every connection and stops local servers, so nothing is left running after Jarvis exits."""
        if self.loop is None:
            return
        services = list(self.services.values())
        self.services.clear()
        for service in services:
            service.stopping = True

        async def stop_all():
            for service in services:
                if service.stop is not None:
                    service.stop.set()
            tasks = [s.task for s in services if s.task is not None]
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=seconds)
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.wait(pending, timeout=1)
            current = asyncio.current_task()
            leftovers = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            for task in leftovers:  # watchdogs and half-finished connections
                task.cancel()
            if leftovers:
                await asyncio.wait(leftovers, timeout=1)

        try:
            asyncio.run_coroutine_threadsafe(stop_all(), self.loop).result(seconds + 3)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop = None


def _uses_oauth(resolved):
    if str(resolved.get("auth", "")).lower() == "none":
        return False
    headers = {str(k).lower() for k in (resolved.get("headers") or {})}
    return "authorization" not in headers or bool(resolved.get("oauth"))


host = Host()
