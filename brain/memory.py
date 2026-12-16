"""Long-term memory: facts about the user, their people and projects that survive restarts.

Stored as JSON in jarvis_memory.json next to main.py (or JARVIS_MEMORY_FILE). The planner sees the
facts on every request, and fills the memory itself with the remember / forget tools.
"""
import datetime
import json
import os
import re
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MAX_FACTS = 200
PROMPT_FACTS = 40
PROMPT_CHARS = 2500
_LOCK = threading.Lock()


def memory_path():
    custom = os.getenv("JARVIS_MEMORY_FILE", "").strip()
    return Path(custom) if custom else PROJECT_ROOT / "jarvis_memory.json"


def load():
    """Returns the list of facts: [{"text": str, "added": "YYYY-MM-DD"}]."""
    try:
        data = json.loads(memory_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    facts = data.get("facts") if isinstance(data, dict) else None
    return [f for f in facts or [] if isinstance(f, dict) and str(f.get("text", "")).strip()]


def _save(facts):
    path = memory_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"facts": facts[-MAX_FACTS:]}, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def _words(text):
    return set(re.findall(r"[a-z0-9']+", str(text).lower()))


def _normalise(text):
    return " ".join(sorted(_words(text)))


def remember(fact):
    fact = " ".join(str(fact or "").split()).strip()
    if not fact:
        raise ValueError("Tell me what to remember.")
    with _LOCK:
        facts = load()
        if any(_normalise(f["text"]) == _normalise(fact) for f in facts):
            return "I already know that."
        facts.append({"text": fact, "added": datetime.date.today().isoformat()})
        _save(facts)
    return "Got it, I'll remember that."


def _matches(fact, about):
    wanted = _words(about) - {"the", "a", "an", "my", "that", "about", "i", "is"}
    return bool(wanted) and wanted <= _words(fact["text"])


def forget(about):
    about = str(about or "").strip()
    if not about:
        raise ValueError("Tell me what to forget.")
    with _LOCK:
        facts = load()
        if about.lower() in {"everything", "all", "all of it"}:
            kept = []
        else:
            kept = [f for f in facts if not _matches(f, about)]
        removed = len(facts) - len(kept)
        if removed:
            _save(kept)
    if not removed:
        return f"I don't have anything saved about {about}."
    return f"Forgot {removed} thing{'s' if removed != 1 else ''} about {about}." if about.lower() not in {
        "everything", "all", "all of it"} else "I've cleared everything I remembered."


def recall(about=None):
    facts = load()
    if about:
        facts = [f for f in facts if _matches(f, about)]
    if not facts:
        return f"I don't have anything saved about {about}." if about else "I haven't saved anything about you yet."
    return "Here's what I remember: " + " ".join(f["text"].rstrip(".") + "." for f in facts[-15:])


_STOP = {"the", "a", "an", "my", "that", "about", "i", "is", "me", "to", "of", "and", "you", "it", "in", "on",
         "for", "what", "can", "please", "jarvis", "do", "this", "with", "at", "be", "are", "was", "who", "how",
         "open", "tell", "your", "have", "has", "will", "just", "now"}
ALWAYS_RECENT = 8  # the newest facts always come along, whatever the request is about


def _stem(word):
    for ending in ("ing", "es", "s"):
        if len(word) > len(ending) + 2 and word.endswith(ending):
            return word[: -len(ending)]
    return word


def _key_words(text):
    return {_stem(w) for w in _words(text) - _STOP}


def relevant(query, limit=PROMPT_FACTS):
    """Facts ranked for a request: ones sharing words with it first, then the newest ones."""
    facts = load()
    if not facts:
        return []
    wanted = _key_words(query or "")
    scored = []
    for index, fact in enumerate(facts):
        overlap = len(wanted & _key_words(fact["text"])) if wanted else 0
        recency = index / max(len(facts), 1)  # 0 (oldest) .. 1 (newest)
        newest = index >= len(facts) - ALWAYS_RECENT
        scored.append((overlap * 2 + recency + (1.5 if newest else 0), index, fact))
    scored.sort(key=lambda item: item[0], reverse=True)
    chosen = sorted(scored[:limit], key=lambda item: item[1])  # keep them in the order they were learned
    return [fact for _, _, fact in chosen]


def prompt_section(query=None):
    """The facts for the planner prompt, or "". With a query, the facts that matter to it come first."""
    lines, size = [], 0
    facts = relevant(query) if query else load()[-PROMPT_FACTS:]
    for fact in reversed(facts):
        line = f"- {fact['text']}"
        if size + len(line) > PROMPT_CHARS:
            break
        lines.append(line)
        size += len(line)
    section = ""
    if lines:
        section = "What you remember about the user (use it, don't recite it):\n" + "\n".join(reversed(lines))
    diary = diary_section(query) if query else ""
    return "\n\n".join(part for part in (section, diary) if part)


# ----- diary: what you did together, day by day ----------------------------------------------------------

DIARY_DAYS = 30
DIARY_PER_DAY = 40


def diary_path():
    custom = os.getenv("JARVIS_DIARY_FILE", "").strip()
    return Path(custom) if custom else PROJECT_ROOT / "jarvis_diary.json"


def _load_diary():
    try:
        data = json.loads(diary_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def log_day(user_text, reply="", when=None):
    """Writes one line about a finished request into today's diary."""
    user_text = " ".join(str(user_text or "").split())
    if not user_text:
        return
    when = when or datetime.datetime.now()
    line = f"{when:%H:%M} {user_text[:160]}"
    reply = " ".join(str(reply or "").split())
    if reply:
        line += f" -> {reply[:160]}"
    with _LOCK:
        diary = _load_diary()
        day = diary.setdefault(when.date().isoformat(), [])
        day.append(line)
        del day[:-DIARY_PER_DAY]
        for old in sorted(diary)[:-DIARY_DAYS]:
            del diary[old]
        path = diary_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(diary, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)


_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _which_day(text, today=None):
    """The date a request talks about ("yesterday", "on monday", "2026-12-14", "last time"), or None."""
    today = today or datetime.date.today()
    text = str(text or "").lower()
    match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if match:
        try:
            return datetime.date.fromisoformat(match.group(1))
        except ValueError:
            pass
    if re.search(r"\b(?:day before yesterday|parso)\b", text):
        return today - datetime.timedelta(days=2)
    if re.search(r"\b(?:yesterday|last night|kal)\b", text):
        return today - datetime.timedelta(days=1)
    if re.search(r"\b(?:today|this morning|earlier|aaj)\b", text):
        return today
    for number, name in enumerate(_WEEKDAYS):
        if re.search(rf"\b(?:on |last )?{name}\b", text):
            back = (today.weekday() - number) % 7 or 7
            return today - datetime.timedelta(days=back)
    if re.search(r"\b(?:last time|where were we|where did we leave|what were we (?:doing|working on)|"
                 r"pick up where|continue (?:from|where))\b", text):
        days = sorted(d for d in _load_diary() if d < today.isoformat())
        return datetime.date.fromisoformat(days[-1]) if days else None
    return None


_PAST = re.compile(r"\b(?:did|were|was|we|had|asked|told|talked|worked|happened|last|earlier|done|kya kiya)\b",
                   re.IGNORECASE)


def diary_section(query):
    """Diary lines for the day a question is about ("what did we do yesterday"), or ""."""
    if not _PAST.search(str(query or "")):
        return ""
    day = _which_day(query)
    if day is None:
        return ""
    lines = _load_diary().get(day.isoformat(), [])
    if not lines:
        return f"Your diary has nothing for {day:%A %d %B}."
    return (f"Your diary for {day:%A %d %B} (what the user asked and what you said; use it to answer, "
            "in a sentence or two):\n" + "\n".join(f"- {line}" for line in lines[-20:]))


def recall_day(day="yesterday"):
    """What the user and Jarvis did on a day, for the recall_day tool."""
    date = _which_day(f"what did we do {day}") or _which_day(day)
    if date is None:
        raise ValueError("Which day? Say today, yesterday, a weekday or a date.")
    lines = _load_diary().get(date.isoformat(), [])
    if not lines:
        return f"I don't have anything written down for {date:%A %d %B}."
    requests = [line.split(" -> ")[0][6:] for line in lines]
    return f"On {date:%A} you asked me to: " + "; ".join(requests[-12:]) + "."
