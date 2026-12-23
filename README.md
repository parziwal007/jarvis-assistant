# J.A.R.V.I.S. — LLM-Driven Voice Assistant for Desktop Automation

A voice assistant that controls a Windows laptop the way you would by hand. Say *"Jarvis, open my
portfolio folder in VS Code and find bugs in the code"* or *"summarize today's mail"*, and an LLM agent
plans the steps and carries them out with real tools: apps, files, email, WhatsApp, calendar, YouTube,
volume, camera and more.

![Jarvis HUD](docs/hud.png)

*The HUD window, shown with sample data.*

<details>
<summary>Start-up animation</summary>

![Start-up animation](docs/intro.gif)
</details>

## Highlights

- **Talk normally.** Whisper speech recognition runs locally; say "Jarvis" once and keep talking for a few
  minutes without repeating it. Background chatter is ignored.
- **103 tools, planned by an LLM agent.** The agent turns a sentence into a short JSON plan of tool calls,
  validated before anything runs. For multi-step jobs it looks at each round's results and plans the next
  step ("check my mail and reply to anything urgent"), then gives a short spoken summary. Common commands
  ("open camera", "volume 40") skip the LLM entirely.
- **Works like a coordinator.** Long jobs ("review my code in the background") run as background tasks
  while Jarvis keeps listening; ask "what are you working on?" or "cancel that". Results are announced
  together when they finish, or held until you're back if you're away.
- **Handles the whole laptop.** Reads the screen and clicks buttons or fills boxes in any app ("click
  Submit", "what does this error say?"), runs PowerShell when no tool fits (read-only commands run at once,
  anything that changes the laptop needs a typed CONFIRM), shows what's slowing the laptop, toggles Wi-Fi,
  Bluetooth and dark mode, renames/zips/unzips files, finds recent files or files by their text, uses the
  clipboard, and runs routines like "summarize my mail every weekday at 9".
- **Plugins and connected services.** Jarvis is an MCP client, so it connects to the same services as
  Claude's connectors: say "connect Notion" (or Gmail, Google Calendar, GitHub, Slack, Linear, Zapier...)
  and sign in once in the browser. Their tools join the agent's tool list; anything that changes something
  waits for a typed CONFIRM. Your own tools are a short Python file in `plugins/`. See
  [plugins/README.md](plugins/README.md).
- **A mini Claude with a J.A.R.V.I.S. manner.** One personality across online, offline and chat: calm, dry
  wit, direct, honest about what failed, asks only when it matters, and always checks before risky steps.
  It reads your mood (rushed, frustrated, tired) and mirrors your language, Hinglish included.
- **Picks the right brain.** Quick commands and chat go to the fast model; anything that needs thinking
  (multi-step jobs, code, explaining, deciding, reading mail) goes to a stronger one
  (`JARVIS_GEMINI_SMART_MODEL`, default `gemini-flash-latest`; `JARVIS_OPENROUTER_SMART_MODEL`,
  `JARVIS_XAI_SMART_MODEL`), falling back to the fast model if it fails. `JARVIS_ROUTING=fast|smart|auto`.
- **Learns you.** `jarvis_profile.json` counts your habits (active hours, favourite tools, cutting it off,
  corrections, Hinglish) and every 20 requests Jarvis looks back over recent chats and writes short style
  notes. Say "be shorter", "call me sir", "no jokes", "always ask before sending", "what have you learned
  about me" or "stop assuming that". `JARVIS_LEARNING=off` stops habit tracking; `JARVIS_ADDRESS=sir|name|none`
  sets the default form of address.
- **Remembers you, online and offline.** "Remember that my sister is Priya" (or facts it picks up on its own)
  go into `jarvis_memory.json`, which every prompt sees (cloud, local Gemma and plain chat) and the offline
  rules read and write; each prompt gets the facts that matter to what you just said. A daily diary
  (`jarvis_diary.json`, 30 days) answers "what did we do yesterday?" or "where were we?". Recent conversation is kept in `jarvis_history.json`, so it survives restarts. "What do you know about me?", "forget Priya".
- **Learns skills from you.** Teach him a workflow ("when I say start my day, open VS Code and read my
  schedule"), correct him ("no, next time open Spotify last") and he keeps it as a skill: a small Markdown
  file in `jarvis_skills/` you can read or edit by hand. Matching skills go into the planner prompt, a step
  that fails while following one is noted so he avoids it next time, and after a multi-step task he offers to
  save it as a skill (nothing is saved without your yes). "What skills do you have?", "show the start my day
  skill", "forget the focus skill" (forgotten skills are kept in `jarvis_skills/.forgotten`). Skills are
  instructions only: they run through the normal tools, so deletes and system changes still need CONFIRM, and
  Jarvis never rewrites his own code. Plugins can call `brain.skills.register_plugin_skill()` so he learns
  when to use their tools.
- **Works online and offline.** Gemini API when online, with a backup Gemini model when it's busy. Offline,
  speech recognition (Whisper) stays local and requests go through three layers: instant built-in rules
  for common commands ("turn off Wi-Fi and set brightness to 30", "what's slowing my laptop"), then
  Google's **Gemma 4** running locally through Ollama for anything else (it can also read screenshots),
  and finally a queue that runs the request when the internet is back. The Gemma size is picked from
  your RAM/GPU (e4b, 12b or 26b) unless you set `JARVIS_LOCAL_MODEL`. Jarvis also switches to the offline
  Windows voice without waiting on network timeouts.
- **Remembers answers (stored cache).** Ask the same standalone question twice ("what is photosynthesis",
  "open Spotify and play lofi") and the second time comes straight from `jarvis_cache.sqlite3` in
  `%LOCALAPPDATA%\JarvisAssistant`, with no model call, even after a restart. It never stores anything
  time-sensitive (time, weather, news, mail, schedule, screen), anything that leans on the conversation or on
  you ("open it", "my..."), offline-model answers, or plans that change or send things; only plans made of
  harmless commands are replayed. Answers keep 24 h (`JARVIS_ANSWER_CACHE_HOURS`), plans 7 days
  (`JARVIS_PLAN_CACHE_DAYS`); "that's wrong" drops the stored answer; `JARVIS_ANSWER_CACHE=off` turns it off.
  The planner prompt also keeps its long fixed part (personality, tools, rules) first and the clock and
  memories last, so Gemini's and Ollama's prompt caches reuse it, and offline Gemma pre-reads it when the
  internet drops and stays loaded for `JARVIS_LOCAL_KEEP_ALIVE` (default 60m).
- **Fast.** Typical command response cut from **15.7 s to 4.8 s** and the wake reply from **6.2 s to 2.3 s**
  (local speech-to-text, LLM-free quick commands, sentence-by-sentence neural speech).
- **Safe by design.** Password lock (PBKDF2 hash, lockout after wrong tries), deletes go to the Recycle Bin
  only after a spoken "yes", messages are sent only to the person you named, power actions need a typed
  confirmation, and secrets are never read or sent.
- **Tested.** 440 automated tests.

## What it can do

| Area | Examples |
|---|---|
| Apps & windows | "open WhatsApp", "close the camera", "force close Notepad" |
| Files & folders | "open my manga project folder", "create a folder called capstone", "move the essay to that folder", "delete the test folder" |
| Writing | "open Notepad and write an essay on climate change", "read it back" |
| Code | "open my html folder in VS Code", "look at the code and find bugs", "what does app.js do?" |
| Email (Gmail) | "summarize today's mail", "read the mail from Rahul", "reply that I'll join at 6", auto-reply when you're away |
| Messaging | "message Rahul on WhatsApp that I'm on my way" → "send it" |
| Calendar | "schedule a meeting at 3", "what's on my schedule today?" (Google Calendar via iCal) |
| Media | "play the Iron Man theme on YouTube", "most viewed GTA 6 trailer", "pause", "next track" |
| Connected services | "connect Notion", "what can you connect to?", "add a Notion page called Ideas", "what's on my Google Calendar tomorrow?" |
| Plugins | "what's the weather in Pune?" (example plugin), "reload plugins" |
| System | "volume up by 20%", "brightness 60", "take a screenshot", "record my screen", "record a video from my camera", "lock the laptop" |

## Big jobs with helper agents

Give Jarvis a whole goal, such as *"find every hotel in Goa without a website, build each one a site, and get ready to call them"*. It plans the job, shows it in the **Agent missions** panel, and works through it in the background while you keep talking:

- **Scout** finds places on OpenStreetMap (free, no key), double-checks each one really has no website, and researches the web.
- **Dev** builds a clean one-page website for every place, and opens a results page with all of them (`show me the results`).
- **Scribe** writes a personal email and a short call script for each place, plus a report.
- **Operator** does ordinary laptop steps with Jarvis's normal tools.

Nothing contacts anyone or goes online by itself. Every email, call, publish and risky laptop action waits in **Awaiting your review**. Approve or reject with the panel buttons, or say *"approve 3"*. Emails open as drafts for you to send; calls open a call sheet with the number, script and site; publishing to Netlify and AI phone calls (ElevenLabs + Twilio, off by default) also need you to type CONFIRM. Jobs are saved in `jarvis_jobs/` and carry on after a restart. Settings are in `.env.example`.

## How it works

```mermaid
flowchart LR
    Mic[Microphone] --> VAD[Voice activity detection]
    VAD --> STT[Whisper speech-to-text]
    STT --> Lock{Password lock}
    Typed[Typed command] --> Lock
    Lock --> Quick{Quick command?}
    Quick -- yes --> Tools
    Quick -- no --> Agent[LLM agent: JSON plan]
    Agent <--> LLM[Gemini API / backup model]
    Agent -- offline --> Offline[Offline rules, then local Gemma 4, then queue]
    Offline --> Tools
    Agent --> Tools[103 tools: apps, files, mail, calendar, media, system]
    Tools --> TTS[Neural text-to-speech]
    TTS --> Speaker[Speaker]
    Mail[Mail watcher] --> TTS
```

| Folder | Purpose |
|---|---|
| `ears/` | Microphone, voice activity detection, Whisper / Vosk speech recognition, wake word |
| `brain/` | LLM providers with fallback (`llm.py`) and the tool-planning agent (`agent.py`) |
| `automation/` | The tools: apps, files, mail (IMAP/SMTP), calendar, camera, code review, password lock |
| `mouth/` | Neural voice (edge-tts) with a phrase cache and an offline fallback voice |
| `ui/` | The HUD window (web page shown with pywebview) |
| `plugins/` | Connected services (MCP) catalog and your own Python tools |
| `desktop_ui.py`, `intro.py` | The classic Tkinter window and start-up animation |
| `tests/` | Automated tests |

## Tech stack

Python · Gemini API · Ollama (Gemma 4) · faster-whisper · Vosk · edge-tts · MCP · pywebview · Tkinter · SQLite · Win32 API (ctypes) ·
IMAP/SMTP · iCalendar · OpenCV · psutil

## Setup (Windows 10/11)

1. Install **Python 3.11+**. For offline AI, install **[Ollama](https://ollama.com)** and pull the Gemma 4
   size for your laptop: `ollama pull gemma4:e4b` (8 GB RAM), `gemma4:12b` (16 GB RAM or 8 GB+ GPU) or
   `gemma4:26b` (32 GB RAM or 16 GB+ GPU). `python jarvis_check.py` tells you which one Jarvis picked.
2. Clone and install:
   ```powershell
   git clone https://github.com/parziwal007/jarvis-assistant.git
   cd jarvis-assistant
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and fill in what you need:
   | Setting | What it's for |
   |---|---|
   | `JARVIS_GEMINI_API_KEY` | Online AI (free key from Google AI Studio) |
   | `JARVIS_EMAIL_ADDRESS`, `JARVIS_EMAIL_APP_PASSWORD` | Reading and sending Gmail (use a Google **app password**) |
   | `JARVIS_CALENDAR_ICS_URL` | Your Google Calendar's *secret address in iCal format* |
   | `JARVIS_USER_NAME` | What Jarvis calls you |
4. Optional: copy `contacts.example.json` to `contacts.json` for WhatsApp and email contacts, and set a
   password with `python set_password.py`.
5. Run it:
   ```powershell
   python main.py
   ```
   `python jarvis_check.py` checks your setup if something doesn't work.
   Jarvis opens in its HUD window (the `pywebview` package, which uses Edge WebView2 built into Windows).
   Set `JARVIS_UI=classic` in `.env` for the older Tk window; Jarvis also falls back to it on its own if
   pywebview or WebView2 is missing. Open `ui/web/index.html` in a browser to see a demo of the HUD.
6. Optional, a one-click shortcut: `python make_shortcut.py` adds **Jarvis** (with an arc-reactor icon) to
   your Desktop and Start menu. It opens Jarvis with no console window (output goes to
   `jarvis_mainframe.log`), brings the window forward if Jarvis is already open, and when you close the
   window Jarvis exits completely and unloads the local Gemma model. Nothing runs at login.
   `python make_shortcut.py --remove` takes the shortcuts away.

The multi-gigabyte Vosk fallback model in `model/` is not included. With the requirements installed,
Jarvis uses faster-whisper by default and downloads its speech model on first run.

Run the tests with `python -m unittest discover -s tests -t .`.

## Privacy

- `.env` and `contacts.json` stay on your computer and are excluded by `.gitignore`. Only a salted hash of
  the password is stored.
- Speech recognition runs locally. Commands, mail summaries and code you ask about are sent to the Gemini
  API. Offline commands and the local Gemma model run entirely on your laptop.
- Your profile, memory and diary (`jarvis_profile.json`, `jarvis_memory.json`, `jarvis_diary.json`) stay on
  your laptop and are git-ignored. The look-back that writes style notes sends recent chats to the same AI
  provider as your commands; it never saves passwords, codes or keys.
- Jarvis never reads `.env` files, keys or files named like passwords, secrets or tokens.

## Limitations

- Windows only (uses Win32 APIs and Windows apps).
- Speech recognition can mishear names; Jarvis double-checks names before sending anything.
- Spotify can open a search but not start a specific song without the paid Web API.
- Camera recording is video only (no sound).

## About

Built by **Sarthak Mishra** as a capstone project at VIT-AP University (B.Tech CSE, AI & ML), 2026.
Licensed under the MIT License.
