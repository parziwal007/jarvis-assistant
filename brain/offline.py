"""Offline mode: common laptop commands without any AI model, and a queue for everything else.

When no cloud model is reachable, the agent sends the request here. Patterns below turn whole commands
("turn off wifi and set brightness to 40") into tool calls. Requests that really need the AI (writing,
questions, mail) are queued and run as background tasks once the internet is back.
"""
import re
import threading
import time

from automation import app, tools

QUEUE_LIMIT = 5
QUEUE_MAX_AGE = 3 * 3600
_queue = []  # (text, source, queued_at)
_lock = threading.Lock()
_watcher = None

FILLER = re.compile(
    r"^(?:(?:hey |ok |okay )?jarvis[, ]*|please |(?:can|could|would|will) you(?: please)? |i want you to |"
    r"i need you to |go ahead and |just )+")
TRAILING = re.compile(r"(?: please| for me| now| right now| jarvis)+$")


def normalise(text):
    text = str(text or "").lower().strip()
    text = re.sub(r"[?!.,]+$", "", text).replace("’", "'")
    text = re.sub(r"\s+", " ", text)
    text = FILLER.sub("", text)
    return TRAILING.sub("", text).strip()


def _wireless(device):
    return "bluetooth" if "blue" in device else "wifi"


def _keys(spoken):
    words = spoken.replace(" plus ", "+").replace("control", "ctrl").replace("escape", "esc")
    words = words.replace("windows key", "win").replace("windows", "win")
    return "+".join(part for part in re.split(r"[+\s]+", words) if part)


def _minutes(amount, unit):
    return int(amount) * (60 if unit.startswith("h") else 1)


ON = r"(on|off)"
RADIO = r"(wi-?fi|wifi|wireless|bluetooth)"
WHERE = r"(?: (?:in|from) (?:the |my )?(downloads|desktop|documents|pictures)(?: folder)?)?"

# (pattern, builder) — builder(match) returns (tool, args). Patterns must match the whole command.
RULES = [
    # --- performance and system info
    (r"(?:what(?:'s| is) )?slowing (?:down )?(?:my |the )?(?:laptop|pc|computer|system)(?: down)?|"
     r"(?:what(?:'s| is) )?using (?:(?:the|so|too) (?:most|much) )?cpu|cpu usage|top processes|"
     r"why is (?:my |the )?(?:laptop|pc|computer) (?:so )?slow", lambda m: ("top_processes", {"by": "cpu"})),
    (r"(?:what(?:'s| is) )?using (?:(?:the|so|too) (?:most|much) )?(?:memory|ram)|(?:memory|ram) usage",
     lambda m: ("top_processes", {"by": "memory"})),
    (r".*\b(?:disk space|storage space|free space|space (?:left|free)|how full is my (?:disk|drive|laptop))\b.*",
     lambda m: ("disk_space", {})),
    (r".*\b(?:ip address|my ip|which wi-?fi|what wi-?fi|wi-?fi (?:name|network|status)|am i (?:connected|online)|"
     r"network (?:status|info))\b.*", lambda m: ("network_info", {})),
    (r"(?:how much )?battery(?: level| status| left| percentage)?|(?:give me )?(?:a )?system status|"
     r"how(?:'s| is) my (?:laptop|pc|computer)(?: doing)?", lambda m: ("system_status", {})),
    # --- wireless, dark mode, brightness
    (rf"(?:turn|switch|put) {ON} (?:the |my )?{RADIO}",
     lambda m: ("set_wireless", {"device": _wireless(m.group(2)), "state": m.group(1)})),
    (rf"(?:turn|switch|put) (?:the |my )?{RADIO} {ON}",
     lambda m: ("set_wireless", {"device": _wireless(m.group(1)), "state": m.group(2)})),
    (rf"(enable|disable) (?:the |my )?{RADIO}",
     lambda m: ("set_wireless", {"device": _wireless(m.group(2)), "state": "on" if m.group(1) == "enable" else "off"})),
    (r"(?:turn|switch|put) (on|off) dark (?:mode|theme)|(?:turn|switch|put) dark (?:mode|theme) (on|off)",
     lambda m: ("set_dark_mode", {"state": m.group(1) or m.group(2)})),
    (r"(?:enable|use|switch to|go) dark (?:mode|theme)|dark mode", lambda m: ("set_dark_mode", {"state": "on"})),
    (r"(?:enable|use|switch to|go) light (?:mode|theme)|light mode|(?:disable|turn off) dark (?:mode|theme)",
     lambda m: ("set_dark_mode", {"state": "off"})),
    (r"(?:set |change |put |turn )?(?:the |screen )?brightness (?:to |at )?(\d{1,3})(?: ?%| percent)?",
     lambda m: ("set_brightness", {"level": int(m.group(1))})),
    (r"(?:increase|raise|turn up) (?:the |screen )?brightness(?: by (\d{1,3})(?: ?%| percent)?)?|brightness up|brighter",
     lambda m: ("set_brightness", {"change": "up", **({"amount": int(m.group(1))} if m.group(1) else {})})),
    (r"(?:decrease|lower|reduce|turn down|dim) (?:the |screen )?(?:brightness|screen)(?: by (\d{1,3})(?: ?%| percent)?)?|"
     r"brightness down|dimmer", lambda m: ("set_brightness", {"change": "down", **({"amount": int(m.group(1))} if m.group(1) else {})})),
    (r"(?:turn on |enable )?airplane mode|(?:turn on |enable )?flight mode", lambda m: ("open_settings", {"page": "airplane mode"})),
    (r"open (?:the )?(.+?) settings|open settings (?:for )?(.+)", lambda m: ("open_settings", {"page": m.group(1) or m.group(2)})),
    # --- windows, apps, media
    (r"(?:minimi[sz]e (?:all|everything)(?: windows)?|show (?:the |my )?desktop)", lambda m: ("window_action", {"action": "minimize_all"})),
    (r"switch (?:the )?windows?|next window|alt tab", lambda m: ("window_action", {"action": "switch_window"})),
    (r"(maximi[sz]e|minimi[sz]e) (?:this|the|that)(?: window)?",
     lambda m: ("window_action", {"action": "maximize" if m.group(1).startswith("maxim") else "minimize"})),
    (r"snap (?:it |this |that |the window )?(?:to the )?(left|right)", lambda m: ("window_action", {"action": f"snap_{m.group(1)}"})),
    (r"close (?:this|the|that) window", lambda m: ("window_action", {"action": "close_window"})),
    (r"close (?:this|the|that) tab", lambda m: ("close_tab", {})),
    (r"(?:force close|kill|terminate|force quit) (?:the |my )?(.+?)(?: app)?", lambda m: ("close_app", {"name": m.group(1), "force": True})),
    (r"end (?:the )?(.+?) process(?:es)?", lambda m: ("end_process", {"name": m.group(1)})),
    (r"(?:close|quit|exit) (?:the |my )?(.+?)(?: app)?", lambda m: ("close_app", {"name": m.group(1)})),
    (r"(?:previous|last|go back a) (?:song|track)|play (?:the )?previous(?: song| track)?",
     lambda m: ("media_control", {"action": "previous"})),
    (r"stop (?:the )?(?:music|song|video|playback)", lambda m: ("media_control", {"action": "stop"})),
    (r"(?:take a |take )?screenshot|capture (?:the|my) screen", lambda m: ("take_screenshot", {})),
    # --- reminders
    (r"remind me (?:in|after) (\d+) (hours?|minutes?|mins?) (?:to |that |about )?(.+)",
     lambda m: ("set_reminder", {"minutes": _minutes(m.group(1), m.group(2)), "message": m.group(3)})),
    (r"remind me (?:to |that |about )?(.+?) (?:in|after) (\d+) (hours?|minutes?|mins?)",
     lambda m: ("set_reminder", {"minutes": _minutes(m.group(2), m.group(3)), "message": m.group(1)})),
    # --- clipboard and screen
    (r"(?:read|what(?:'s| is) (?:on|in)) (?:my |the )?clipboard|what did i (?:just )?copy|read what i (?:just )?copied",
     lambda m: ("read_clipboard", {})),
    (r"copy (.+) to (?:the |my )?clipboard", lambda m: ("copy_to_clipboard", {"text": m.group(1)})),
    (r"what(?:'s| is) on (?:my |the )?screen|read (?:my |the )?screen|what(?:'s| is) open|what window is this",
     lambda m: ("list_controls", {})),
    (r"click (?:on )?(?:the )?(.+?)(?: button| link| tab)?", lambda m: ("click_on", {"target": m.group(1)})),
    (r"press (.+)", lambda m: ("press_keys", {"keys": _keys(m.group(1))})),
    (r"type (?!(?:an? |the )?(?:\d+[- ]word )?(?:essay|letter|email|paragraph|story|poem|summary|reply)\b)(.+)",
     lambda m: ("type_text", {"text": m.group(1)})),
    # --- files
    (r"what did i download(?: today)?|(?:show|list) (?:my )?(?:recent |latest |today's )?downloads|recent downloads",
     lambda m: ("recent_files", {"days": 1, "folder": "downloads"})),
    (rf"(?:show|list|what are) (?:my )?(?:recent|latest|today's) (?:files|(pdfs?|images?|videos?|documents?)){WHERE}",
     lambda m: ("recent_files", {"days": 1, **({"kind": m.group(1)} if m.group(1) else {}),
                                 **({"folder": m.group(2)} if m.group(2) else {})})),
    (r"rename (?:the )?(?:file |folder )?(.+?) (?:to|as) (.+)", lambda m: ("rename_item", {"name": m.group(1), "new_name": m.group(2)})),
    (r"(?:unzip|extract) (?:the )?(.+?)(?: zip| file)?", lambda m: ("unzip_item", {"name": m.group(1) if m.group(1).endswith(".zip") else m.group(1) + ".zip"})),
    (r"(?:zip|compress) (?:the )?(?:file |folder )?(.+)", lambda m: ("zip_item", {"name": m.group(1)})),
    (r"(?:search (?:my |the )?files for|which files (?:mention|contain|have)|find files (?:with|containing)) (.+)",
     lambda m: ("search_in_files", {"text": m.group(1)})),
    (r"empty (?:the |my )?recycle bin", lambda m: ("empty_recycle_bin", {})),
    (r"(?:clean|clear|delete|remove) (?:up )?(?:my |the )?temp(?:orary)? files", lambda m: ("clean_temp_files", {})),
    (r"delete (?:the )?(?:file |folder )?(.+)", lambda m: ("delete_item", {"name": m.group(1)})),
    (r"open (?:the )?file (.+)", lambda m: ("open_file", {"name": m.group(1)})),
    (r"(?:create|make)(?: me)?(?: a| an)?(?: new)? folder(?: (?:called|named|with the name))? (?!(?:on|in|inside) )(.+?)"
     r"(?: (?:on|in|inside) (?:the |my )?(desktop|downloads|documents|pictures|music|videos|that folder|.+? folder))?|"
     r"new folder (?:called|named) (.+?)(?: (?:on|in|inside) (?:the |my )?(.+?))?",
     lambda m: ("create_folder", {"name": m.group(1) or m.group(3),
                                  **({"location": m.group(2) or m.group(4)} if (m.group(2) or m.group(4)) else {})})),
    # --- tasks, memory, routines, presence
    (r"what are you (?:working on|doing)|(?:list|show) (?:the |my )?(?:background )?tasks",
     lambda m: ("list_tasks", {})),
    (r"(?:cancel|stop) (?:that|the|this) (?:background )?task|cancel task (\d+)",
     lambda m: ("cancel_task", {"which": m.group(1) or "latest"})),
    (r"remember (?:that )?(.+)", lambda m: ("remember", {"fact": m.group(1)})),
    (r"what do you (?:know|remember) about me", lambda m: ("recall", {})),
    (r"what do you (?:know|remember) about (.+)", lambda m: ("recall", {"about": m.group(1)})),
    (r"forget (?:about |that )?(.+)", lambda m: ("forget", {"about": m.group(1)})),
    (r"(?:list|show|what are) my routines", lambda m: ("list_routines", {})),
    (r"i(?:'m| am) (?:going out|busy|away|heading out|not available)", lambda m: ("set_availability", {"status": "away"})),
    (r"i(?:'m| am) back", lambda m: ("set_availability", {"status": "available"})),
]
RULES = [(re.compile(pattern), builder) for pattern, builder in RULES]
SPLIT = re.compile(r",? (?:and then|and also|then|and) ")


def match(text):
    """(tool, args) for one whole command, or None."""
    command = normalise(text)
    if not command:
        return None
    for pattern, builder in RULES:
        found = pattern.fullmatch(command)
        if found:
            return builder(found)
    return None


def plan(text):
    """A list of (tool, args) when every part of the command is understood offline, else None."""
    single = match(text)
    parts = SPLIT.split(normalise(text))
    if len(parts) > 1:
        steps = [match(part) for part in parts]
        if all(steps):
            return steps
    return [single] if single else None


ASK_FOLDER_NAME = re.compile(r"(?:create|make)(?: me)?(?: a| an)?(?: new)? folder"
                             r"(?: (?:on|in|inside) (?:the |my )?(desktop|downloads|documents|pictures|music|videos))?")
NAME_IT = re.compile(r"(?:name|call) it (.+)|(?:its|the) name (?:is|should be) (.+)")
_pending_folder = {}  # set after "create a folder" without a name: {"where": ...}
QUEUE_LIST = re.compile(r"what(?:'s| is) (?:waiting|queued|in the queue)|(?:list|show) (?:the )?(?:queue|waiting requests)")
QUEUE_CLEAR = re.compile(r"(?:clear|empty|cancel) (?:the )?(?:queue|waiting requests|queued requests)")


def handle(text):
    """Runs the command offline. Returns a reply, a ConfirmationRequest, or None if it isn't understood."""
    command = normalise(text)
    if QUEUE_LIST.fullmatch(command):
        waiting = queued()
        return ("Waiting for the internet: " + "; ".join(waiting) + ".") if waiting else "Nothing is waiting."
    if QUEUE_CLEAR.fullmatch(command):
        return clear_queue()
    asked = ASK_FOLDER_NAME.fullmatch(command)
    if asked:
        _pending_folder.clear()
        _pending_folder["where"] = asked.group(1)
        return "What should I call the new folder?"
    named = NAME_IT.fullmatch(command)
    if named and _pending_folder:
        where = _pending_folder.pop("where", None)
        _pending_folder.clear()
        text = f"create a folder called {named.group(1) or named.group(2)}" + (f" in {where}" if where else "")
        command = normalise(text)
    steps = plan(command)
    if not steps:
        return None
    said = []
    for tool, args in steps:
        print(f"[Offline] {tool} {args}")
        try:
            outcome = tools.execute(tool, args)
        except tools.ToolError as exc:
            said.append(str(exc))
            break
        if isinstance(outcome, app.ConfirmationRequest):
            prompt = " ".join([*said, outcome.prompt]).strip()
            return app.ConfirmationRequest(outcome.action, outcome.payload, prompt)
        if outcome:
            said.append(str(outcome))
    return " ".join(said) or "Done."


# ------------------------------------------------------------------ queue
def queue_request(text, source="typed"):
    """Keeps a request that needs the AI until the internet is back."""
    now = time.time()
    with _lock:
        _queue[:] = [item for item in _queue if now - item[2] < QUEUE_MAX_AGE]
        if len(_queue) >= QUEUE_LIMIT:
            return (f"I'm offline and already have {QUEUE_LIMIT} requests waiting for the internet. "
                    "Laptop commands like volume, Wi-Fi, apps and files still work.")
        _queue.append((text, source, now))
        waiting = len(_queue)
    extra = f" That makes {waiting} waiting." if waiting > 1 else ""
    return ("I'm offline, so I can't do that one yet. I'll do it as soon as the internet is back." + extra +
            " Laptop commands still work meanwhile.")


def queued():
    with _lock:
        return [item[0] for item in _queue]


def clear_queue():
    with _lock:
        count = len(_queue)
        _queue.clear()
    return f"Cleared {count} waiting request{'s' if count != 1 else ''}." if count else "Nothing is waiting."


def take_queue():
    now = time.time()
    with _lock:
        items = [(text, source) for text, source, at in _queue if now - at < QUEUE_MAX_AGE]
        _queue.clear()
    return items


def start_watcher(is_online, runner, interval=15):
    """Runs queued requests through runner(text, source) once is_online() turns true."""
    global _watcher
    if _watcher is not None:
        return

    def loop():
        while True:
            time.sleep(interval)
            if not queued():
                continue
            try:
                online = is_online()
            except Exception:
                online = False
            if online:
                for text, source in take_queue():
                    try:
                        runner(text, source)
                    except Exception as exc:  # e.g. two background tasks already running: try again later
                        print(f"[Offline] Couldn't start queued request {text!r} yet: {exc}")
                        queue_request(text, source)

    _watcher = threading.Thread(target=loop, name="jarvis-offline-queue", daemon=True)
    _watcher.start()
