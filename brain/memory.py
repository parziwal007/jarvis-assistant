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


def prompt_section():
    """The facts for the planner prompt (most recent first wins when trimming), or ""."""
    lines, size = [], 0
    for fact in reversed(load()[-PROMPT_FACTS:]):
        line = f"- {fact['text']}"
        if size + len(line) > PROMPT_CHARS:
            break
        lines.append(line)
        size += len(line)
    if not lines:
        return ""
    return "What you remember about the user (use it, don't recite it):\n" + "\n".join(reversed(lines))
