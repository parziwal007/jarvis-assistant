"""A cache on disk of the answers and plans Jarvis has already worked out, so asking the same thing again is
instant and needs no language model at all, even after a restart.

What is stored: the planner's JSON for a request (the reply, plus the tool calls when it's a simple laptop
command), keyed by the request's words. Where: jarvis_cache.sqlite3 in %LOCALAPPDATA%\\JarvisAssistant
(~/.cache/jarvis_assistant elsewhere, or JARVIS_CACHE_FILE).

What is never stored, because a saved answer would be wrong or unsafe the second time:
- anything about time or things that change: the time, today, weather, news, prices, mail, schedule, screen...
- anything that leans on the conversation ("open it", "do that again", "yes") or on the user ("my", "I"),
- plans whose tools change or send things (writing, deleting, messaging, mail, PowerShell...) or that needed
  several rounds; only plans made entirely of harmless commands (open an app, play music, set the volume...).
  Replaying one runs the commands again for real, exactly as a fresh plan would.
- answers from the offline model (a cloud answer is better), and jokes or "something else" requests.

Answers last JARVIS_ANSWER_CACHE_HOURS (default 24), plans JARVIS_PLAN_CACHE_DAYS (default 7). A change to
Jarvis's prompt, tools or the user's talking preferences starts a fresh cache. "That's wrong" or "try again"
drops the cached answer for the previous request. JARVIS_ANSWER_CACHE=off turns it all off.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_ENTRIES = 500
MAX_WORDS = 40  # long, detailed requests rarely repeat word for word

# Plans made only of these may be replayed: they open, play or adjust things and are fine to run again.
SAFE_PLAN_TOOLS = frozenset({
    "open_app", "open_folder", "open_website", "open_settings", "private_browse", "youtube_play",
    "youtube_search", "spotify_play", "web_search", "media_control", "set_volume", "set_brightness",
    "set_dark_mode", "take_screenshot", "window_action", "close_tab", "lock_screen", "system_status",
    "disk_space", "network_info",
})

# The answer would be different next time.
_CHANGES = re.compile(
    r"\b(?:time|clock|date|day|today|tonight|tomorrow|yesterday|now|right now|currently|current|latest|recent|"
    r"newest|new|this (?:week|month|year|morning|evening)|next (?:week|month)|last (?:week|month|night)|ago|"
    r"weather|temperature|rain|forecast|news|headlines?|score|match|live|price|prices|cost|rate|stock|stocks|"
    r"bitcoin|crypto|trending|update|mail|mails|email|emails|inbox|message|messages|whatsapp|schedule|"
    r"calendar|meeting|meetings|event|events|remind|reminder|battery|cpu|ram|memory|slow|running|screen|"
    r"clipboard|copied|download|downloads|downloaded|tasks?|routines?|working on|status|online|offline|"
    r"random|joke|jokes|riddle|story|poem|another|something else|surprise|again|still)\b",
    re.IGNORECASE,
)

# The request leans on the conversation or on what Jarvis knows about the user.
_CONTEXT = re.compile(
    r"\b(?:it|its|it's|that|this|these|those|they|them|their|he|him|his|she|her|there|here|same|above|"
    r"previous|last one|earlier|before|instead|also|too|more|yes|yeah|yep|no|nope|ok|okay|sure|do it|"
    r"go ahead|send|confirm|cancel|stop|i|i'm|im|me|my|mine|myself|we|our|us|remember|forget|you said)\b",
    re.IGNORECASE,
)

# The user wasn't happy with the last answer.
_UNHAPPY = re.compile(
    r"\b(?:that's wrong|that is wrong|wrong answer|not right|incorrect|try again|think again|are you sure|"
    r"not what i (?:asked|meant)|do better|no that's not)\b",
    re.IGNORECASE,
)

_lock = threading.Lock()
_stats = {"hits": 0, "stores": 0}
_last = {"key": None}  # the entry behind the latest answer (any thread: each HUD request runs on its own)


def enabled():
    return os.getenv("JARVIS_ANSWER_CACHE", "on").strip().lower() not in {"off", "0", "false", "no", "none"}


def _hours(name, default):
    try:
        return max(0.0, float(os.getenv(name, "").strip() or default))
    except ValueError:
        return float(default)


def answer_ttl():
    return _hours("JARVIS_ANSWER_CACHE_HOURS", 24) * 3600


def plan_ttl():
    return _hours("JARVIS_PLAN_CACHE_DAYS", 7) * 86400


def path():
    custom = os.getenv("JARVIS_CACHE_FILE", "").strip()
    if custom:
        return Path(custom)
    base = os.getenv("LOCALAPPDATA")
    folder = Path(base) / "JarvisAssistant" if base else Path.home() / ".cache" / "jarvis_assistant"
    return folder / "jarvis_cache.sqlite3"


def normalise(text):
    text = str(text or "").lower()
    text = re.sub(r"^(?:(?:hey|ok|okay|hi)\s+)?jarvis\b[\s,.:!?-]*", "", text.strip())
    text = re.sub(r"\b(?:please|kindly|can you|could you|would you|will you|just)\b", " ", text)
    text = re.sub(r"[^\w\s']", " ", text)
    return " ".join(text.split())


def cacheable_request(user_text):
    """True when the request's answer can be saved and reused: it stands on its own and won't go stale."""
    words = normalise(user_text)
    count = len(words.split())
    if count < 2 or count > MAX_WORDS:
        return False
    return not (_CHANGES.search(words) or _CONTEXT.search(words) or _UNHAPPY.search(words))


def is_unhappy(user_text):
    return bool(_UNHAPPY.search(str(user_text or "")))


def _key(user_text, spoken, fingerprint):
    raw = json.dumps([normalise(user_text), bool(spoken), fingerprint], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _connect():
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(target), timeout=2)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS answers ("
        " key TEXT PRIMARY KEY, request TEXT NOT NULL, kind TEXT NOT NULL, plan TEXT NOT NULL,"
        " created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 0)"
    )
    return connection


def lookup(user_text, spoken, fingerprint):
    """Returns the stored planner JSON (a str) for this request, or None."""
    _last["key"] = None
    if not enabled() or not cacheable_request(user_text):
        return None
    key = _key(user_text, spoken, fingerprint)
    now = time.time()
    try:
        with _lock, closing(_connect()) as connection, connection:
            row = connection.execute("SELECT plan, expires_at FROM answers WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            if row[1] <= now:
                connection.execute("DELETE FROM answers WHERE key = ?", (key,))
                return None
            connection.execute("UPDATE answers SET used_at = ?, hits = hits + 1 WHERE key = ?", (now, key))
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Couldn't read the answer cache: %s", exc)
        return None
    _last["key"] = key
    _stats["hits"] += 1
    return row[0]


def plan_is_storable(plan):
    """plan: the parsed planner output (agent.parse_plan plus continue/background)."""
    if not isinstance(plan, dict) or plan.get("continue") or plan.get("background"):
        return False
    actions = plan.get("actions") or []
    if not actions:
        return bool(str(plan.get("reply") or "").strip())
    return all(isinstance(a, dict) and a.get("tool") in SAFE_PLAN_TOOLS for a in actions)


def store(user_text, spoken, fingerprint, plan, raw_content, source="cloud"):
    """Saves the planner's answer when it's safe to reuse. Returns True when it was saved."""
    if not enabled() or source != "cloud" or not cacheable_request(user_text) or not plan_is_storable(plan):
        return False
    kind = "plan" if plan.get("actions") else "answer"
    ttl = plan_ttl() if kind == "plan" else answer_ttl()
    if ttl <= 0:
        return False
    key = _key(user_text, spoken, fingerprint)
    now = time.time()
    try:
        with _lock, closing(_connect()) as connection, connection:
            connection.execute(
                "INSERT OR REPLACE INTO answers (key, request, kind, plan, created_at, expires_at, used_at, hits)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (key, normalise(user_text), kind, raw_content, now, now + ttl, now),
            )
            connection.execute("DELETE FROM answers WHERE expires_at <= ?", (now,))
            connection.execute(
                "DELETE FROM answers WHERE key IN (SELECT key FROM answers ORDER BY used_at DESC LIMIT -1 OFFSET ?)",
                (MAX_ENTRIES,),
            )
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Couldn't write the answer cache: %s", exc)
        return False
    _last["key"] = key
    _stats["stores"] += 1
    return True


def forget_last():
    """Drops the answer that was just given (the user said it was wrong)."""
    key, _last["key"] = _last["key"], None
    if not key:
        return False
    try:
        with _lock, closing(_connect()) as connection, connection:
            return connection.execute("DELETE FROM answers WHERE key = ?", (key,)).rowcount > 0
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Couldn't update the answer cache: %s", exc)
        return False


def clear():
    try:
        with _lock, closing(_connect()) as connection, connection:
            connection.execute("DELETE FROM answers")
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Couldn't clear the answer cache: %s", exc)


def stats():
    """{"entries", "hits", "stores"}: hits and stores since Jarvis started."""
    entries = 0
    try:
        with _lock, closing(_connect()) as connection:
            entries = connection.execute("SELECT COUNT(*) FROM answers WHERE expires_at > ?", (time.time(),)).fetchone()[0]
    except (OSError, sqlite3.Error):
        pass
    return {"entries": entries, **_stats}
