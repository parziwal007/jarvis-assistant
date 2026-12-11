"""Seeing and using what's on screen: read the window in front, click its buttons, fill its fields.

Uses Windows UI Automation (pywinauto, "uia" backend), which works for most apps without coordinates.
When that can't answer a question (images, canvases, games), a screenshot goes to Gemini vision.
"""
import difflib
import os
import re
import subprocess
import tempfile
from pathlib import Path

JARVIS_TITLES = ("J.A.R.V.I.S.",)
LISTED_TYPES = ("Button", "Edit", "Hyperlink", "MenuItem", "TabItem", "CheckBox", "RadioButton", "ComboBox",
                "ListItem", "Document", "SplitButton", "TreeItem")
FIELD_TYPES = ("Edit", "ComboBox", "Document")
MAX_LISTED = 60
MAX_SCAN = 1500


class ScreenError(Exception):
    """Something on screen couldn't be read or used; the message is for the user."""


def _require_windows():
    if os.name != "nt":
        raise ScreenError("Screen control only works on Windows.")


def _desktop():
    _require_windows()
    try:
        from pywinauto import Desktop
    except ImportError as exc:
        raise ScreenError("Screen control needs pywinauto. Run: pip install pywinauto") from exc
    return Desktop(backend="uia")


def _title(window):
    try:
        return window.window_text() or ""
    except Exception:
        return ""


def target_window(name=None):
    """The window the user is working in: the top visible window that isn't Jarvis, or one whose title
    contains `name`."""
    windows = []
    for window in _desktop().windows():
        try:
            if not window.is_visible() or window.is_minimized():
                continue
        except Exception:
            continue
        title = _title(window)
        if title and not title.startswith(JARVIS_TITLES) and title not in {"Program Manager", "Taskbar"}:
            windows.append(window)
    if name:
        wanted = str(name).lower()
        matches = [w for w in windows if wanted in _title(w).lower()]
        if not matches:
            raise ScreenError(f"I can't see a window called {name}.")
        return matches[0]
    if not windows:
        raise ScreenError("I can't see any open window.")
    return windows[0]


def _info(element):
    info = element.element_info
    return (info.name or "").strip(), info.control_type or ""


def _controls(window):
    """(name, control_type, element) for the useful, visible controls in a window."""
    found = []
    try:
        elements = window.descendants()
    except Exception as exc:
        raise ScreenError(f"I couldn't read that window: {exc}") from exc
    for element in elements[:MAX_SCAN]:
        try:
            name, kind = _info(element)
            if kind in LISTED_TYPES and (name or kind in FIELD_TYPES) and element.is_visible():
                found.append((name, kind, element))
        except Exception:
            continue
    return found


def describe(window_name=None):
    """A short text description of the window: title and the controls you can use."""
    window = target_window(window_name)
    controls = _controls(window)
    groups = {}
    for name, kind, _ in controls[:MAX_LISTED]:
        label = name or "(unnamed)"
        groups.setdefault(kind, [])
        if label not in groups[kind]:
            groups[kind].append(label)
    parts = [f"{kind}s: {', '.join(names[:15])}" for kind, names in groups.items()]
    summary = "; ".join(parts) if parts else "no buttons or fields I can read"
    return f"The window in front is {_title(window)}. It has {summary}."


def _norm(text):
    return re.sub(r"[^a-z0-9 ]+", "", str(text).lower()).strip()


def best_match(target, controls, kinds=None):
    """Picks the control whose name best matches what the user said. Exact > starts with > contains > fuzzy."""
    wanted = _norm(target)
    if not wanted:
        return None
    pool = [c for c in controls if not kinds or c[1] in kinds]
    for test in (lambda n: n == wanted, lambda n: n.startswith(wanted), lambda n: wanted in n):
        hits = [c for c in pool if c[0] and test(_norm(c[0]))]
        if hits:
            return min(hits, key=lambda c: len(c[0]))
    names = [_norm(c[0]) for c in pool if c[0]]
    close = difflib.get_close_matches(wanted, names, n=1, cutoff=0.75)
    if close:
        return next(c for c in pool if c[0] and _norm(c[0]) == close[0])
    return None


def click(target, window_name=None):
    window = target_window(window_name)
    controls = _controls(window)
    match = best_match(target, controls)
    if match is None:
        options = ", ".join(sorted({c[0] for c in controls if c[0]})[:12])
        raise ScreenError(f"I can't find {target} in {_title(window)}." + (f" I can see: {options}." if options else ""))
    name, kind, element = match
    try:
        element.invoke()
    except Exception:
        try:
            element.click_input()
        except Exception as exc:
            raise ScreenError(f"I found {name} but couldn't click it: {exc}") from exc
    return f"Clicked {name}."


def fill(field, text, window_name=None, press_enter=False):
    window = target_window(window_name)
    controls = _controls(window)
    match = best_match(field, controls, FIELD_TYPES) if field else None
    if match is None:
        fields = [c for c in controls if c[1] in FIELD_TYPES]
        if field and fields:
            names = ", ".join(c[0] or "(unnamed)" for c in fields[:10])
            raise ScreenError(f"I can't find a {field} box. The boxes I can see are: {names}.")
        if len(fields) != 1:
            raise ScreenError("Which box should I type in?" if fields else "I can't find a box to type in.")
        match = fields[0]
    name, _, element = match
    try:
        element.set_edit_text(str(text))
    except Exception:
        try:
            element.click_input()
            element.type_keys(str(text), with_spaces=True, pause=0.01)
        except Exception as exc:
            raise ScreenError(f"I couldn't type into {name or 'that box'}: {exc}") from exc
    if press_enter:
        element.type_keys("{ENTER}")
    return f"Typed into {name or 'the box'}."


SCREENSHOT_SCRIPT = (
    "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
    "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
    "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
    "$g=[System.Drawing.Graphics]::FromImage($bmp);"
    "$g.CopyFromScreen($b.Left,$b.Top,0,0,$bmp.Size);"
    "$bmp.Save($env:JARVIS_SHOT,[System.Drawing.Imaging.ImageFormat]::Png)"
)


def screenshot_bytes():
    _require_windows()
    path = Path(tempfile.gettempdir()) / "jarvis_screen.png"
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", SCREENSHOT_SCRIPT],
                   env={**os.environ, "JARVIS_SHOT": str(path)}, capture_output=True, timeout=15, check=False)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ScreenError("I couldn't capture the screen.") from exc
    finally:
        path.unlink(missing_ok=True)
    return data


def look(question=None):
    """Answers a question about the screen: Gemini vision first, the UI Automation text as a backup."""
    from brain import llm

    question = question or "What's on the screen right now?"
    try:
        return llm.look_at_image(question, screenshot_bytes())
    except (RuntimeError, ScreenError) as exc:
        print(f"[Screen] Vision unavailable ({exc}); reading the window instead.")
    return describe()
