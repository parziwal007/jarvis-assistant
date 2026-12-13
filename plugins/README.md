# Plugins and connected services

Jarvis can be extended in two ways:

1. **Connected services.** These are the same MCP connectors Claude uses: Gmail, Google Calendar, Notion, GitHub, Slack, Linear, Zapier and many more. You don't write any code. Say "connect Notion" and sign in.
2. **Python plugins.** A small `.py` file in this folder that gives Jarvis new tools. Use it for anything that has an API but no MCP server, or for your own scripts.

Useful things to say:

| Say | What happens |
| --- | --- |
| "What can you connect to?" | Lists what's connected, what needs attention, and what you can add |
| "Connect Notion" / "connect my Google Calendar" | Adds the service and opens your browser to sign in |
| "Disconnect Gmail" | Turns it off (add "and forget the login" to remove the saved sign-in) |
| "Reload plugins" | Picks up Python plugins you added or edited |

After a service connects, just ask for what you want: "what's on my calendar tomorrow", "add a Notion page called Ideas", "any new issues on my repo". The planner sees the service's tools and picks the right ones.

## Safety

* Tools that a service marks as read-only (search, list, get...) run straight away.
* Anything that can change something (send, create, update, delete) shows what it's about to do and waits for you to type **CONFIRM**, like shutdown and delete already do.
* To skip the prompt for one tool you trust, add its name to `"auto_approve"` for that service in `mcp_servers.json`.
* Sign-ins are kept in `jarvis_mcp_tokens.json`, encrypted with your Windows login, and never leave the laptop except to go to the service itself. `.gitignore` keeps them, `mcp_servers.json` and `.env` out of git.

## Connected services (MCP)

### Ready-made services

`plugins/mcp_catalog.json` has entries for Gmail, Google Calendar, Drive, Docs, Sheets and Tasks, Notion, Linear, Atlassian (Jira and Confluence), Asana, Canva, Todoist, Sentry, Vercel, Supabase, Stripe, Hugging Face, GitHub, Slack, Zapier, Files (your Documents and Desktop), Browser automation and a Web page reader.

Most of them need nothing from you except signing in. A few need one-time setup:

* **Google (Gmail, Calendar, Drive, Docs, Sheets, Tasks).** Google doesn't let apps register themselves, so you create your own free OAuth client once:
  1. Open the Google Cloud console and create a project. Use "Personal mode onboarding" if it's offered; it turns on the Workspace MCP services for you. Otherwise enable the Gmail, Calendar, Drive, Docs, Sheets and Tasks APIs, plus their `...mcp.googleapis.com` MCP services.
  2. Set up the OAuth consent screen as **External**, and add your own Gmail address as a test user.
  3. Create credentials, then an **OAuth client ID** of type **Web application**. Add `http://localhost:33418/callback` as an authorized redirect URI.
  4. Put the client ID and secret in `.env`:
     ```
     GOOGLE_OAUTH_CLIENT_ID=1234-abc.apps.googleusercontent.com
     GOOGLE_OAUTH_CLIENT_SECRET=GOCSPX-...
     ```
  5. Restart Jarvis and say "connect Gmail". The same client works for every Google service.
* **GitHub.** Create a fine-grained personal access token at github.com/settings/tokens and add `GITHUB_TOKEN=...` to `.env`.
* **Slack.** Slack only accepts its own registered apps. Create an app at api.slack.com/apps, add `http://localhost:33418/callback` as a redirect URL, and put `SLACK_CLIENT_ID` and `SLACK_CLIENT_SECRET` in `.env`.
* **Zapier** reaches about 8,000 apps through one link. Copy your personal MCP URL from mcp.zapier.com into `.env` as `ZAPIER_MCP_URL`.
* **Files, Browser automation** run on the laptop and need [Node.js](https://nodejs.org). **Web page reader** needs `pip install uv`.

### Adding any other MCP server

Thousands of services publish an MCP server. To add one, put it in `mcp_servers.json` in the Jarvis folder. The file uses the same shape as Claude Desktop's config, so you can paste entries from a service's docs:

```json
{
  "mcpServers": {
    "my_service": {
      "url": "https://mcp.example.com/mcp"
    },
    "my_local_tool": {
      "command": "npx",
      "args": ["-y", "some-mcp-server"],
      "env": {"API_KEY": "${SOME_API_KEY}"}
    }
  }
}
```

Then say "connect my service". Every field Jarvis understands:

| Field | Meaning |
| --- | --- |
| `url` | A remote server (Streamable HTTP). Jarvis signs in with OAuth automatically when the server asks for it. |
| `transport` | `"sse"` for older servers that only offer SSE. |
| `headers` | Extra HTTP headers, e.g. `{"Authorization": "Bearer ${MY_TOKEN}"}` for servers that use an API key. |
| `oauth` | For services without self-registration: `client_id`, `client_secret`, `scopes` (list) and `extra_params` (added to the sign-in link). |
| `auth` | `"none"` to never try OAuth. |
| `command`, `args`, `env`, `cwd` | A local server that Jarvis starts and stops itself. |
| `title`, `aliases` | How you call it ("connect gcal"). |
| `tools` / `exclude_tools` | Only use these tools, or skip these. Jarvis uses at most 40 tools per service unless you list them. |
| `confirm` | `"writes"` (default: CONFIRM for anything not read-only), `"destructive"` (only for deletes and overwrites), or `"never"`. |
| `auto_approve` | Tool names that never need CONFIRM. |
| `offline` | `true` if it works without internet, so the local model can use it too. |
| `timeout`, `connect_timeout` | Seconds to wait for one call (default 60) and for connecting (default 90). |
| `disabled` | `true` to keep the entry but not connect it. |

`${NAME}` anywhere in an entry is read from `.env`. If a name isn't set, the service shows "needs setting up" instead of connecting.

Services in `mcp_servers.json` reconnect each time Jarvis starts. At startup Jarvis never opens your browser: if a sign-in has expired, the service shows "needs you to sign in", and saying "connect ..." signs in again. Local servers are stopped when you close Jarvis.

## Python plugins

Copy `_template.py` to a new file such as `plugins/todoist.py`, edit it, and say "reload plugins". `weather.py` is a working example that needs no API key. Ask "what's the weather in Pune".

```python
"""Todoist tasks."""
from automation.plugins import setting, tool

PLUGIN = {
    "name": "Todoist",
    "requires": ["TODOIST_TOKEN"],   # stays off until these .env keys are set
    "needs_internet": True,
}

@tool("List today's Todoist tasks.")
def todoist_today():
    ...                                # return a sentence to speak, or a dict/list of data

@tool("Add a Todoist task.", confirm=True,
      content=("str", True, "the task"),
      due=("str", False, "when, in plain words"))
def todoist_add(content, due=None):
    ...
```

The rules:

* Every function with `@tool(...)` becomes a tool. The description tells the planner what it does and when to use it, so write it the way you'd explain it to a person.
* Arguments are `name=(kind, required, hint)`. The kind is one of `str`, `int`, `number`, `bool`, `list`, `object` or `any`.
* If you **return a short sentence**, Jarvis says it. If you **return a dict, a list or long text**, Jarvis treats it as data, reads it, and answers in its own words.
* `confirm=True` means you type CONFIRM before it runs. Use it for anything that sends, buys, deletes or changes something.
* `offline=True` lets the offline local model use the tool too.
* `setting("KEY")` reads `.env`. `notify("...")` shows and speaks a message later, e.g. from a timer.
* Optional `on_load()` and `on_unload()` functions run when the plugin is turned on and off.
* Raise an exception with a clear message when something goes wrong. Jarvis says the message, and nothing crashes.
* A plugin can't replace a built-in tool. If the names clash, its tool is skipped with a note in the log.
* Files and folders starting with `_` are ignored. A plugin can also be a folder with an `__init__.py`.
* "Disconnect weather" turns a plugin off (it's remembered in `jarvis_plugins.json`), and "connect weather" turns it back on.

Plugins are ordinary Python that runs inside Jarvis with your permissions. Only add plugins you wrote or have read.
