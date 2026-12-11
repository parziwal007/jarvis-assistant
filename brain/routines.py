"""Routines: requests Jarvis runs by itself on a schedule ("summarize my mail every weekday at 9").

Saved in jarvis_routines.json (or JARVIS_ROUTINES_FILE). A scheduler thread checks every 20 seconds and hands
due requests to a runner (the UI runs them as background tasks, so results are announced or held).
"""
import datetime
import json
import os
import re
import threading
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_lock = threading.Lock()
_last_run = {}  # routine id -> "YYYY-MM-DD HH:MM" it last ran
_thread = None


def routines_path():
    custom = os.getenv("JARVIS_ROUTINES_FILE", "").strip()
    return Path(custom) if custom else PROJECT_ROOT / "jarvis_routines.json"


def load():
    try:
        data = json.loads(routines_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in data.get("routines", []) if isinstance(r, dict) and r.get("request")] if isinstance(
        data, dict) else []


def _save(routines):
    path = routines_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"routines": routines}, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def parse_time(text):
    match = re.fullmatch(r"\s*(\d{1,2})(?:[:.](\d{2}))?\s*([ap])?\.?\s*m?\.?\s*", str(text or "").lower())
    if not match:
        raise ValueError("Tell me the time, like 9 am or 18:30.")
    hour, minute, half = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if half == "p" and hour < 12:
        hour += 12
    if half == "a" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        raise ValueError("That isn't a real time.")
    return f"{hour:02d}:{minute:02d}"


def parse_days(text):
    key = str(text or "every day").strip().lower()
    if key in {"", "every day", "everyday", "daily", "all", "each day"}:
        return list(DAY_NAMES)
    if key in {"weekdays", "weekday", "every weekday", "monday to friday", "mon-fri"}:
        return DAY_NAMES[:5]
    if key in {"weekends", "weekend", "every weekend"}:
        return DAY_NAMES[5:]
    days = [day for day in DAY_NAMES if re.search(rf"\b{day}", key)]
    if not days:
        raise ValueError("Say which days: every day, weekdays, weekends, or days like Monday and Thursday.")
    return days


def _days_label(days):
    if days == DAY_NAMES:
        return "every day"
    if days == DAY_NAMES[:5]:
        return "on weekdays"
    if days == DAY_NAMES[5:]:
        return "on weekends"
    return "on " + ", ".join(day.capitalize() for day in days)


def _label(routine):
    return f"{routine['request']} at {routine['time']} {_days_label(routine['days'])}"


def add(request, at, days="every day"):
    request = " ".join(str(request or "").split())
    if not request:
        raise ValueError("What should I do on that schedule?")
    routine = {"request": request, "time": parse_time(at), "days": parse_days(days)}
    with _lock:
        routines = load()
        routine["id"] = max([r.get("id", 0) for r in routines] + [0]) + 1
        routines.append(routine)
        _save(routines)
    return f"Okay, I'll {_label(routine)}."


def describe():
    routines = load()
    if not routines:
        return "You don't have any routines yet."
    return "Your routines: " + "; ".join(f"{r['id']}. {_label(r)}" for r in routines) + "."


def remove(which):
    key = str(which or "").strip().lower()
    with _lock:
        routines = load()
        if key in {"all", "everything", "all of them"}:
            kept = []
        else:
            digits = "".join(ch for ch in key if ch.isdigit())
            kept = [r for r in routines if not (
                (digits and r.get("id") == int(digits)) or (not digits and key and key in r["request"].lower()))]
        removed = len(routines) - len(kept)
        if removed:
            _save(kept)
    if not removed:
        return f"I couldn't find a routine matching {which}. " + describe()
    return f"Removed {removed} routine{'s' if removed != 1 else ''}."


def due(now=None, routines=None):
    """Routines whose time is now (this minute) and that haven't run this minute yet."""
    now = now or datetime.datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    day = DAY_NAMES[now.weekday()]
    ready = []
    for routine in load() if routines is None else routines:
        if routine["time"] == now.strftime("%H:%M") and day in routine["days"] and _last_run.get(routine["id"]) != stamp:
            _last_run[routine["id"]] = stamp
            ready.append(routine)
    return ready


def start(runner, interval=20):
    """Starts the scheduler thread once; runner(request_text) is called for each due routine."""
    global _thread
    if _thread is not None:
        return

    def loop():
        while True:
            for routine in due():
                try:
                    runner(routine["request"])
                except Exception as exc:  # keep the scheduler alive
                    print(f"[Routines] {routine['request']} failed to start: {exc}")
            time.sleep(interval)

    _thread = threading.Thread(target=loop, name="jarvis-routines", daemon=True)
    _thread.start()
