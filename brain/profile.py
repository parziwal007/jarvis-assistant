"""What Jarvis learns about how its user likes to work and be talked to.

Kept on the laptop in jarvis_profile.json (or JARVIS_PROFILE_FILE). Three kinds of knowledge:

- preferences the user set in words ("be shorter", "don't call me sir"): they win over everything else;
- habits counted from every request (active hours, favourite tools, voice or typing, cutting Jarvis off,
  correcting it, Hinglish), which need no model call;
- style notes the model writes when it looks back over recent conversations (every REFLECT_EVERY
  requests, in the background), e.g. "Prefers the answer first, then one line of why".

The planner prompt gets a short "how to talk to them" section built from all three, plus a mood hint
for the request at hand. Passwords and secrets are never stored (security.hide runs first in the UI, and
reflection is told never to note them).
"""
import datetime
import json
import os
import re
import threading
from collections import Counter
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MAX_NOTES = 25
PROMPT_NOTES = 12
RECENT_KEEP = 30
REFLECT_EVERY = 20
_LOCK = threading.Lock()
_reflecting = threading.Event()

PREFERENCES = {
    "address": ("sir", "name", "none"),
    "verbosity": ("short", "normal", "detailed"),
    "humour": ("off", "light", "more"),
    "language": ("auto", "english", "hinglish"),
}
DEFAULTS = {"address": "name", "verbosity": "normal", "humour": "light", "language": "auto"}

# Common Hindi words written in Latin letters: enough of them in a request means the user speaks Hinglish.
HINGLISH = {
    "hai", "hain", "kya", "kar", "karo", "karna", "kardo", "mera", "meri", "mere", "mujhe", "tum", "aap",
    "yaar", "bhai", "acha", "accha", "theek", "thik", "nahi", "nahin", "haan", "abhi", "kal", "aaj", "bata",
    "batao", "chalo", "chal", "kuch", "kaise", "kaisa", "kyun", "kyu", "matlab", "wala", "wali", "jaldi",
    "bas", "sab", "bol", "bolo", "dekho", "dekh", "suno", "sun", "ho", "hoga", "gaya", "raha", "rahi",
}
_CORRECTION = re.compile(
    r"^(?:no+|nope|wrong|not that|that's not|that is not)\b|\b(?:i meant|i said|not what i (?:asked|meant|said)|"
    r"you got it wrong|that's wrong|listen properly)\b",
    re.IGNORECASE,
)
_FRUSTRATED = re.compile(
    r"\b(?:ugh+|wtf|damn|dammit|useless|stupid|again\?|for god'?s sake|seriously|come on|i already said|"
    r"how many times|why (?:can't|won't|didn't) you)\b|!{2,}",
    re.IGNORECASE,
)
_RUSHED = re.compile(r"\b(?:quick(?:ly)?|fast|hurry|asap|right now|jaldi|in a rush|no time)\b", re.IGNORECASE)
_LOW = re.compile(
    r"\b(?:i'?m (?:so )?(?:tired|exhausted|sad|stressed|down|bored|sick|not feeling)|bad day|rough day|"
    r"can't sleep|feeling low|anxious|worried)\b",
    re.IGNORECASE,
)
_HAPPY = re.compile(r"\b(?:awesome|amazing|great job|nice one|love it|perfect|yay|let'?s go|haha|lol)\b",
                    re.IGNORECASE)


def profile_path():
    custom = os.getenv("JARVIS_PROFILE_FILE", "").strip()
    return Path(custom) if custom else PROJECT_ROOT / "jarvis_profile.json"


def _empty():
    return {"preferences": {}, "notes": [], "stats": {}, "recent": [], "since_reflection": 0}


def load():
    try:
        data = json.loads(profile_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    profile = _empty()
    for key, default in profile.items():
        value = data.get(key, default)
        profile[key] = value if isinstance(value, type(default)) else default
    profile["last_reflection"] = data.get("last_reflection")
    return profile


def _save(profile):
    path = profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    profile["notes"] = profile["notes"][-MAX_NOTES:]
    profile["recent"] = profile["recent"][-RECENT_KEEP:]
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def preference(key):
    """The user's own setting, else JARVIS_<KEY> from .env, else the default."""
    chosen = load()["preferences"].get(key)
    if chosen in PREFERENCES.get(key, ()):
        return chosen
    from_env = os.getenv(f"JARVIS_{key.upper()}", "").strip().lower()
    return from_env if from_env in PREFERENCES.get(key, ()) else DEFAULTS[key]


_ALIASES = {
    "address": {"sir": "sir", "boss": "sir", "title": "sir", "name": "name", "my name": "name",
                "none": "none", "nothing": "none", "neither": "none", "plain": "none"},
    "verbosity": {"short": "short", "shorter": "short", "brief": "short", "concise": "short", "less": "short",
                  "normal": "normal", "medium": "normal", "default": "normal", "detailed": "detailed",
                  "longer": "detailed", "more detail": "detailed", "long": "detailed", "more": "detailed"},
    "humour": {"off": "off", "none": "off", "no": "off", "serious": "off", "light": "light", "normal": "light",
               "some": "light", "more": "more", "funny": "more", "high": "more", "lots": "more"},
    "language": {"auto": "auto", "english": "english", "hindi": "hinglish", "hinglish": "hinglish",
                 "mix": "hinglish"},
}
_KEY_ALIASES = {"call me": "address", "address": "address", "name": "address", "length": "verbosity",
                "verbosity": "verbosity", "detail": "verbosity", "humor": "humour", "humour": "humour",
                "jokes": "humour", "wit": "humour", "language": "language"}


def set_preference(key, value):
    """Changes how Jarvis talks, e.g. ("verbosity", "short") or ("address", "name"). Returns what to say."""
    key = _KEY_ALIASES.get(str(key or "").strip().lower(), str(key or "").strip().lower())
    if key not in PREFERENCES:
        raise ValueError("I can change how I address you, how much I say, my humour, or the language.")
    raw = str(value or "").strip().lower()
    chosen = _ALIASES[key].get(raw, raw)
    if chosen not in PREFERENCES[key]:
        raise ValueError(f"For {key} I can do {', '.join(PREFERENCES[key])}.")
    with _LOCK:
        profile = load()
        profile["preferences"][key] = chosen
        _save(profile)
    return {
        ("address", "sir"): "Very good, sir.",
        ("address", "name"): f"Sure, {_user_name()}.",
        ("address", "none"): "Understood. No titles.",
        ("verbosity", "short"): "Noted. I'll keep it short.",
        ("verbosity", "normal"): "Back to my usual length.",
        ("verbosity", "detailed"): "Noted. I'll give you more detail.",
        ("humour", "off"): "Understood. Strictly business.",
        ("humour", "light"): "A little wit, then.",
        ("humour", "more"): "Delighted. I'll try to be funnier than I strictly need to be.",
        ("language", "auto"): "I'll follow whatever language you use.",
        ("language", "english"): "English it is.",
        ("language", "hinglish"): "Theek hai, Hinglish it is.",
    }[(key, chosen)]


def learn(note, source="user"):
    """Saves one style note ("Likes a joke after a long task"). Returns what to say."""
    note = " ".join(str(note or "").split()).strip().rstrip(".")
    if not note:
        raise ValueError("Tell me what to keep in mind.")
    with _LOCK:
        profile = load()
        if _add_note(profile, note, source):
            _save(profile)
            return "Noted. I'll keep that in mind."
    return "I already had that one."


def _add_note(profile, note, source):
    wanted = _words(note)
    for existing in profile["notes"]:
        have = _words(existing.get("text", ""))
        if wanted and len(wanted & have) / max(len(wanted | have), 1) >= 0.7:
            return False
    profile["notes"].append({"text": note, "added": datetime.date.today().isoformat(), "source": source})
    return True


def forget(about):
    about = str(about or "").strip()
    if not about:
        raise ValueError("Tell me what to forget.")
    with _LOCK:
        profile = load()
        if about.lower() in {"everything", "all", "all of it", "it all"}:
            profile = _empty()
            _save(profile)
            return "Done. I've reset everything I'd learned about your style and habits."
        wanted = _words(about) - _STOP
        kept = [n for n in profile["notes"] if not (wanted and wanted <= _words(n.get("text", "")))]
        removed = len(profile["notes"]) - len(kept)
        profile["notes"] = kept
        if removed:
            _save(profile)
    if not removed:
        return f"I hadn't learned anything about {about}."
    return f"Forgotten. I'll stop assuming that about {about}."


def _words(text):
    return {w.rstrip("s") if len(w) > 3 else w for w in re.findall(r"[a-z0-9']+", str(text).lower())}


_STOP = {"the", "a", "an", "my", "that", "about", "i", "is", "me", "to", "of", "and", "you", "it"}


def _user_name():
    try:
        from automation import tools

        return tools.user_name()
    except Exception:
        return "sir"


# ----- habits, counted from every request ---------------------------------------------------------------

def mood(text):
    """A rough read of the user's mood from one request: frustrated, rushed, low, happy or None."""
    text = str(text or "")
    if _FRUSTRATED.search(text):
        return "frustrated"
    if _LOW.search(text):
        return "low"
    if _RUSHED.search(text):
        return "rushed"
    if _HAPPY.search(text):
        return "happy"
    return None


def is_hinglish(text):
    words = re.findall(r"[a-z]+", str(text).lower())
    hits = sum(1 for word in words if word in HINGLISH)
    return hits >= 2 or (hits == 1 and len(words) <= 4)


def observe(user_text, source="typed", tools_used=(), reply="", now=None):
    """Counts one finished request. Starts a background look-back every REFLECT_EVERY requests."""
    user_text = " ".join(str(user_text or "").split())
    if not user_text or source == "routine" or not learning_on():
        return
    now = now or datetime.datetime.now()
    with _LOCK:
        profile = load()
        stats = profile["stats"]
        stats["requests"] = stats.get("requests", 0) + 1
        hours = stats.setdefault("hours", {})
        hours[str(now.hour)] = hours.get(str(now.hour), 0) + 1
        stats[source] = stats.get(source, 0) + 1
        used = stats.setdefault("tools", {})
        for tool in tools_used:
            used[tool] = used.get(tool, 0) + 1
        if len(used) > 60:
            stats["tools"] = dict(Counter(used).most_common(40))
        words = len(user_text.split())
        stats["avg_words"] = round(stats.get("avg_words", words) * 0.9 + words * 0.1, 2)
        if _CORRECTION.search(user_text):
            stats["corrections"] = stats.get("corrections", 0) + 1
        if is_hinglish(user_text):
            stats["hinglish"] = stats.get("hinglish", 0) + 1
        profile["recent"].append({"at": now.isoformat(timespec="minutes"), "user": user_text[:400],
                                  "jarvis": str(reply or "")[:300], "via": source})
        profile["since_reflection"] = profile.get("since_reflection", 0) + 1
        due = profile["since_reflection"] >= REFLECT_EVERY
        _save(profile)
    if due and os.getenv("JARVIS_REFLECT", "on").strip().lower() not in {"off", "0", "false", "no"}:
        start_reflection()


def learning_on():
    """JARVIS_LEARNING=off in .env stops Jarvis noting habits (what you set in words still works)."""
    return os.getenv("JARVIS_LEARNING", "on").strip().lower() not in {"off", "0", "false", "no"}


def note_cut_off():
    """The user talked over Jarvis or stopped it mid-reply: a hint it talks too much."""
    if not learning_on():
        return
    with _LOCK:
        profile = load()
        profile["stats"]["cut_offs"] = profile["stats"].get("cut_offs", 0) + 1
        _save(profile)


def _active_hours(hours):
    """A phrase like "usually around 10 PM to 2 AM" from the busiest hours, or ""."""
    total = sum(hours.values())
    if total < 15:
        return ""
    busiest = sorted((int(h) for h, n in hours.items() if n >= total * 0.06))
    if not busiest:
        return ""
    def label(hour):
        return datetime.time(hour % 24).strftime("%I %p").lstrip("0")
    return f"{label(busiest[0])} to {label((busiest[-1] + 1) % 24)}"


def habits(profile=None):
    """Plain-language lines about the user's habits (only the ones with enough evidence)."""
    profile = profile or load()
    stats = profile["stats"]
    requests = stats.get("requests", 0)
    lines = []
    if requests < 10:
        return lines
    span = _active_hours(stats.get("hours", {}))
    if span:
        lines.append(f"They're usually on the laptop from about {span}.")
    top = [name for name, count in Counter(stats.get("tools", {})).most_common(4) if count >= 3]
    if top:
        lines.append("What they ask for most: " + ", ".join(name.replace("_", " ") for name in top) + ".")
    voice = stats.get("voice", 0)
    if voice >= 5 and stats.get("cut_offs", 0) >= max(3, voice * 0.15):
        lines.append("They often cut you off mid-reply: get to the point in the first few words.")
    if stats.get("corrections", 0) >= max(3, requests * 0.1):
        lines.append("They've had to correct you a fair bit: check what they mean before guessing big.")
    if stats.get("hinglish", 0) >= max(3, requests * 0.15):
        lines.append("They often speak Hinglish.")
    if stats.get("avg_words", 10) <= 5:
        lines.append("They talk in short commands, so answer in kind.")
    return lines


def effective_verbosity(profile=None):
    chosen = preference("verbosity")
    if chosen != "normal":
        return chosen
    profile = profile or load()
    stats = profile["stats"]
    voice = stats.get("voice", 0)
    if voice >= 5 and stats.get("cut_offs", 0) >= max(3, voice * 0.15):
        return "short"
    return "normal"


def prompt_section(user_text=None, now=None):
    """The "how to talk to them" part of the system prompt."""
    profile = load()
    name = _user_name()
    now = now or datetime.datetime.now()
    lines = []
    address = preference("address")
    if address == "sir":
        lines.append(f"Address {name} as \"sir\" now and then, the way a trusted butler would; use their name "
                     "only occasionally. Never in every sentence.")
    elif address == "name":
        lines.append(f"Call them {name} now and then (not every reply); never \"sir\".")
    else:
        lines.append("Don't use titles like \"sir\"; use their name rarely.")
    verbosity = effective_verbosity(profile)
    lines.append({
        "short": "They want it short: one sentence when you can, two at most, unless they ask for more.",
        "normal": "Keep spoken replies to one to three sentences unless they ask for detail.",
        "detailed": "They like detail: explain fully, but still lead with the answer.",
    }[verbosity])
    humour = preference("humour")
    lines.append({
        "off": "No jokes or banter: purely practical.",
        "light": "A dry, understated line of wit is welcome when the moment allows; never when they're "
                 "stressed or something failed.",
        "more": "They enjoy your humour: be playful and witty, as long as the job still gets done.",
    }[humour])
    language = preference("language")
    if language == "hinglish":
        lines.append("Reply in natural Hinglish (Hindi and English mixed, in Latin letters).")
    elif language == "english":
        lines.append("Always reply in English, even if they mix in Hindi.")
    else:
        lines.append("Mirror their language: if they speak Hinglish, answer in easy Hinglish; otherwise English.")
    lines.extend(habits(profile))
    notes = [n["text"] for n in profile["notes"][-PROMPT_NOTES:]]
    if notes:
        lines.append("What you've learned about their style: " + "; ".join(notes) + ".")
    if 0 <= now.hour < 5:
        lines.append("It's the middle of the night for them; keep it calm and brief, and you may note the hour "
                     "once if it's relevant.")
    current = mood(user_text)
    if current == "frustrated":
        lines.append("Right now they sound frustrated: no jokes, a quick plain apology at most, then fix it.")
    elif current == "rushed":
        lines.append("Right now they're in a hurry: act first, say as little as possible.")
    elif current == "low":
        lines.append("Right now they sound low or tired: be kind and human about it in a few words before "
                     "anything else, without being preachy.")
    elif current == "happy":
        lines.append("Right now they're in a good mood: match the energy a little.")
    return f"How {name} likes you to talk (follow this, never mention it):\n" + "\n".join(f"- {l}" for l in lines)


def describe():
    """Says what Jarvis has learned (for "what have you learned about me")."""
    profile = load()
    parts = []
    address = preference("address")
    parts.append({"sir": "I call you sir", "name": f"I call you {_user_name()}",
                  "none": "I don't use titles"}[address])
    parts.append({"short": "keep things short", "normal": "keep replies fairly brief",
                  "detailed": "give you plenty of detail"}[effective_verbosity(profile)])
    sentence = f"So far: {parts[0]} and {parts[1]}."
    extras = [line.replace("They're", "You're").replace("They ", "You ").replace("They've", "You've")
              .replace("they ", "you ").replace("their", "your") for line in habits(profile)]
    notes = [n["text"] for n in profile["notes"][-6:]]
    if extras:
        sentence += " " + " ".join(extras)
    if notes:
        sentence += " I've also noticed: " + "; ".join(notes) + "."
    if not extras and not notes:
        sentence += " I'm still getting to know your habits; give me a few more days."
    return sentence


# ----- looking back over recent conversations -------------------------------------------------------------

REFLECT_PROMPT = (
    "You help a personal voice assistant called Jarvis get to know its one user. Below are its style notes so "
    "far and its latest conversations with them. Work out lasting things about HOW the user likes to work "
    "and be spoken to (length, tone, humour, words they use for things, when they want confirmation, what "
    "annoys them, routines and habits) and lasting FACTS about them (people, projects, likes). Only include "
    "what the conversations clearly show; skip one-offs. Never include passwords, codes, keys, money or health "
    "details. Respond with ONE JSON object: {\"notes\": [short style notes, at most 4], \"facts\": [self-"
    "contained sentences, at most 4], \"drop\": [existing notes the conversations now contradict, copied "
    "exactly]}. Use empty lists when nothing new was learned."
)


def start_reflection():
    """Runs reflect() on a background thread, at most one at a time."""
    if _reflecting.is_set():
        return False
    _reflecting.set()

    def work():
        try:
            reflect()
        except Exception as exc:
            print(f"[Profile] Look-back skipped: {exc}")
        finally:
            _reflecting.clear()

    threading.Thread(target=work, daemon=True, name="jarvis-reflect").start()
    return True


def reflect():
    """Asks the model what the latest conversations say about the user; saves new notes and facts."""
    from brain import llm, memory

    profile = load()
    recent = profile["recent"][-RECENT_KEEP:]
    if len(recent) < 5:
        return []
    notes = [n["text"] for n in profile["notes"]]
    transcript = "\n".join(f"[{r.get('at', '')}] User: {r.get('user', '')}\nJarvis: {r.get('jarvis', '')}"
                           for r in recent)
    message = (f"Style notes so far: {json.dumps(notes, ensure_ascii=False)}\n\nLatest conversations:\n"
               f"{transcript}")
    content, ok = llm.complete([{"role": "user", "content": message}], REFLECT_PROMPT, max_tokens=600,
                               json_mode=True)
    if not ok:
        return []
    data = _load_json(content) or {}
    learned = []
    with _LOCK:
        profile = load()
        drop = {str(d).strip().lower() for d in data.get("drop") or [] if isinstance(d, str)}
        if drop:
            profile["notes"] = [n for n in profile["notes"] if n.get("text", "").strip().lower() not in drop]
        for note in (data.get("notes") or [])[:4]:
            if isinstance(note, str) and note.strip() and not _looks_secret(note):
                if _add_note(profile, note.strip().rstrip("."), "reflection"):
                    learned.append(note.strip())
        profile["since_reflection"] = 0
        profile["last_reflection"] = datetime.datetime.now().isoformat(timespec="minutes")
        _save(profile)
    for fact in (data.get("facts") or [])[:4]:
        if isinstance(fact, str) and fact.strip() and not _looks_secret(fact):
            try:
                memory.remember(fact)
            except ValueError:
                pass
    if learned:
        print(f"[Profile] Learned: {'; '.join(learned)}")
    return learned


_SECRET = re.compile(r"\b(?:password|passcode|pin|otp|api key|token|secret|cvv|card number)\b|\d{6,}",
                     re.IGNORECASE)


def _looks_secret(text):
    return bool(_SECRET.search(str(text)))


def _load_json(text):
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.IGNORECASE)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    try:
        data = json.loads(cleaned[start:end + 1]) if start != -1 and end > start else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
