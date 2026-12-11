"""Background tasks: long jobs run on their own thread so Jarvis keeps listening.

The agent starts a task with start(title, work); work(cancel_event) returns the text to report. Finished
results are announced through the notifier, grouped when several finish close together, and held while
the user is away (they come back with the next command, or when the user returns).
"""
import itertools
import threading
import time

MAX_RUNNING = 2
BATCH_SECONDS = 3.0
_ids = itertools.count(1)
_lock = threading.Lock()
_tasks = {}       # id -> Task
_finished = []    # reports waiting to be announced
_held = []        # reports kept while the user was away
_confirmation = None  # a ConfirmationRequest raised by a background task
_flush_timer = None
_notifier = None
_is_away = None


class Task:
    def __init__(self, title):
        self.id = next(_ids)
        self.title = title
        self.status = "running"   # running / done / failed / cancelled
        self.result = ""
        self.started = time.time()
        self.ended = None
        self.cancel = threading.Event()


def configure(notifier=None, is_away=None):
    """notifier(text) shows and speaks a message; is_away() says whether to hold reports."""
    global _notifier, _is_away
    _notifier, _is_away = notifier, is_away


def running():
    with _lock:
        return [task for task in _tasks.values() if task.status == "running"]


def start(title, work):
    """Runs work(cancel_event) on a background thread. Returns the Task, or raises RuntimeError when busy."""
    title = " ".join(str(title or "a task").split())[:80]
    with _lock:
        if sum(task.status == "running" for task in _tasks.values()) >= MAX_RUNNING:
            raise RuntimeError("I'm already running two background tasks. Ask me to cancel one, or wait a moment.")
        task = Task(title)
        _tasks[task.id] = task
    threading.Thread(target=_run, args=(task, work), name=f"jarvis-task-{task.id}", daemon=True).start()
    return task


def _run(task, work):
    try:
        outcome = work(task.cancel)
    except Exception as exc:  # report, never crash Jarvis
        task.status, task.result = "failed", f"{task.title} failed: {exc}"
    else:
        if task.cancel.is_set():
            task.status, task.result = "cancelled", ""
        elif hasattr(outcome, "prompt") and hasattr(outcome, "payload"):  # ConfirmationRequest
            _set_confirmation(outcome)
            task.status, task.result = "done", outcome.prompt
        else:
            task.status, task.result = "done", "" if outcome == "" else str(outcome or "Done.")
    task.ended = time.time()
    if task.result:
        _report(task)


def _set_confirmation(request):
    global _confirmation
    with _lock:
        _confirmation = request


def take_confirmation():
    """A confirmation a background task is waiting on (main.py adopts it), or None."""
    global _confirmation
    with _lock:
        request, _confirmation = _confirmation, None
    return request


def _report(task):
    global _flush_timer
    line = task.result if task.result.lower().startswith(task.title.lower()) else f"{task.title}: {task.result}"
    with _lock:
        _finished.append(line)
        if _flush_timer is None:
            _flush_timer = threading.Timer(BATCH_SECONDS, flush)
            _flush_timer.daemon = True
            _flush_timer.start()


def flush():
    """Announces finished reports together, or holds them while the user is away."""
    global _flush_timer
    with _lock:
        lines, _finished[:] = list(_finished), []
        _flush_timer = None
        away = bool(_is_away and _safe(_is_away))
        if away or _notifier is None:
            _held.extend(lines)
            return
    if lines:
        prefix = "Background task finished. " if len(lines) == 1 else f"{len(lines)} background tasks finished. "
        _notifier(prefix + " ".join(lines))


def _safe(check):
    try:
        return check()
    except Exception:
        return False


def take_held():
    """Reports kept while the user was away, as one sentence (or "")."""
    with _lock:
        lines, _held[:] = list(_held), []
    return ("While you were away: " + " ".join(lines)) if lines else ""


def snapshot(keep_finished=60):
    """For the window: [{id, title, status, seconds}] for running tasks and ones that ended recently."""
    now = time.time()
    with _lock:
        items = list(_tasks.values())
    shown = []
    for task in items:
        ended = getattr(task, "ended", None)
        if task.status != "running" and ended is not None and now - ended > keep_finished:
            continue
        seconds = int((ended or now) - task.started)
        shown.append({"id": task.id, "title": task.title, "status": task.status, "seconds": seconds})
    return shown


def describe():
    active = running()
    if not active:
        return "I'm not working on anything in the background."
    parts = [f"{task.title} (task {task.id}, {int(time.time() - task.started)} seconds so far)" for task in active]
    return "I'm working on: " + "; ".join(parts) + "."


def cancel(which=None):
    """Cancels the task whose number or title matches, or the only/latest running one."""
    active = running()
    if not active:
        return "Nothing is running in the background."
    target = None
    key = str(which or "").strip().lower()
    if key in {"", "it", "that", "this", "the task", "latest", "last"}:
        target = active[-1]
    elif key in {"all", "everything", "all of them"}:
        for task in active:
            task.cancel.set()
        return f"Cancelling {len(active)} background task{'s' if len(active) != 1 else ''}."
    else:
        digits = "".join(ch for ch in key if ch.isdigit())
        target = next((t for t in active if digits and t.id == int(digits)), None) or next(
            (t for t in active if key in t.title.lower()), None)
    if target is None:
        return f"I couldn't find a running task matching {which}. " + describe()
    target.cancel.set()
    return f"Cancelling {target.title}. It stops after the current step."


def reset():
    """For tests."""
    global _confirmation, _flush_timer
    with _lock:
        _tasks.clear()
        _finished.clear()
        _held.clear()
        _confirmation = None
        if _flush_timer is not None:
            _flush_timer.cancel()
        _flush_timer = None
