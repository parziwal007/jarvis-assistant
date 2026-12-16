"""Jarvis's modern window: an HTML page (ui/web) in a native Windows window, through pywebview.

pywebview uses Edge WebView2, which ships with Windows 10 and 11. The page draws the animated orb,
streams replies word by word, and shows background tasks, memory and the online/offline state.

All the logic stays here in Python. The page polls JarvisBridge.poll() about 14 times a second and gets
the queued events plus the microphone level; it calls send() and wake() back. See ui/web/app.js for
the event list.

Run Jarvis with JARVIS_UI=classic to get the older Tk window (desktop_ui.py) instead.
"""
import datetime
import os
import queue
import socket
import threading
import time
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent / "web"

STEP_NAMES = {
    "open_app": "Opening", "close_app": "Closing", "write_in_notepad": "Writing in Notepad",
    "web_search": "Searching the web", "youtube_play": "Playing on YouTube", "check_email": "Checking mail",
    "reply_to_email": "Replying to mail", "draft_email": "Drafting an email", "whatsapp_message": "Messaging on WhatsApp",
    "get_schedule": "Checking your calendar", "schedule_event": "Adding to your calendar", "review_code": "Reviewing code",
    "find_file": "Finding", "open_file": "Opening", "open_folder": "Opening folder", "read_screen": "Reading the screen",
    "click_on": "Clicking", "fill_in": "Filling in", "run_powershell": "Running PowerShell", "remember": "Remembering",
    "set_volume": "Setting volume", "set_brightness": "Setting brightness", "take_screenshot": "Taking a screenshot",
    "system_status": "Checking the laptop", "top_processes": "Checking what's running", "search_in_files": "Searching files",
}
ACK_DELAY = 1.2  # seconds of silent work before Jarvis says what it's doing
FILLER_DELAY = 2.5  # seconds with no answer to a spoken request before a short "one sec"
STOP_WORDS = {"stop", "stop it", "stop talking", "stop reading", "stop speaking", "be quiet", "quiet", "shut up",
              "enough", "that's enough", "thats enough", "ok stop", "okay stop", "jarvis stop", "stop jarvis"}
PRIVATE_ARGS = {"text", "body", "message", "content", "password", "reply"}  # never shown on a step


def same_words(a, b):
    """'Done.' and 'done' are the same thing to say."""
    def words(text):
        return " ".join("".join(c if c.isalnum() else " " for c in str(text or "").lower()).split())
    return bool(words(a)) and words(a) == words(b)


def step_label(tool, args):
    """'open_app', {'name': 'Spotify'} -> 'Opening Spotify'."""
    name = STEP_NAMES.get(tool) or tool.replace("_", " ").capitalize()
    detail = ""
    for key, value in (args or {}).items():
        if key in PRIVATE_ARGS or not isinstance(value, (str, int, float)) or isinstance(value, bool):
            continue
        value = " ".join(str(value).split())
        if value:
            detail = value if len(value) <= 40 else value[:39] + "…"
            break
    return f"{name} {detail}".strip() if detail and tool in STEP_NAMES else (f"{name}: {detail}" if detail else name)


class JarvisBridge:
    """What the page can call (pywebview exposes the public methods as window.pywebview.api.*)."""

    def __init__(self, app):
        self._app = app

    def ready(self):
        self._app.page_ready()
        return True

    def poll(self):
        return self._app.take_events()

    def send(self, text):
        self._app.submit(str(text or ""))
        return True

    def review(self, number, decision):
        """The review panel's Approve / Reject buttons: handled like the typed command "approve 3"."""
        verb = "approve" if str(decision).lower() == "approve" else "reject"
        self._app.submit(f"{verb} {int(number)}")
        return True

    def wake(self):
        if self._app.stop_speaking():  # clicking the orb while Jarvis talks cuts it short
            return True
        wake_up = getattr(self._app.listener, "wake_up", None)
        if wake_up:
            wake_up()
        return True


class Job:
    """One command being answered. Cancelled when the user says or types something new first."""

    def __init__(self, source, text):
        self.source, self.text = source, text
        self.cancel = threading.Event()
        self.thread = None
        self.counted = False  # counted in JarvisApp.busy until it finishes or is interrupted
        self.answered = threading.Event()  # the final answer is ready
        self.acknowledged = ""  # what Jarvis already said while working ("Opening your mail.")
        self.planned = threading.Event()  # the AI has decided what to do (an acknowledgement may follow)


class JarvisApp:
    def __init__(self, handle_command, listener, speak):
        self.handle_command = handle_command
        self.listener = listener
        self.speak = speak
        self.window = None
        self.running = True
        self.events = queue.Queue()
        self.commands = queue.Queue()
        self.speech_lock = threading.Lock()
        self.busy = 0
        self._busy_lock = threading.Lock()
        self.state = None
        self.error_text = ""
        self.online = None
        self.commands_done = 0
        self.command_thread = None
        self.current_job = None
        self._speaking = False
        self._job_lock = threading.Lock()
        self._started = False
        self._last_tasks = None
        self._memory_stamp = None

        try:
            from automation import security
        except ImportError:
            security = None
        self.security = security
        try:
            from automation import tools

            self.user = tools.user_name()
        except Exception:
            self.user = "Sarthak"

    # ------------------------------------------------------------ to the page
    def emit(self, kind, payload=None):
        self.events.put([kind, payload])

    def take_events(self):
        events = []
        try:
            while len(events) < 200:
                events.append(self.events.get_nowait())
        except queue.Empty:
            pass
        mic_level = getattr(self.listener, "mic_level", None)
        try:
            mic = float(mic_level()) if mic_level else 0.0
        except Exception:
            mic = 0.0
        return {"events": events, "mic": mic}

    def set_state(self, state):
        if state != self.state:
            self.state = state
            self.emit("state", {"state": state, "sub": self.error_text if state == "error" else None})

    # ------------------------------------------------------------ start-up
    def page_ready(self):
        """The page has loaded: start everything once, then show the boot lines."""
        if self._started:
            return
        self._started = True
        self.emit("status", self._status())
        locked = self.security is not None and self.security.is_locked()
        enabled = self.security is not None and self.security.enabled()
        self.emit("boot", [
            ["Voice recognition", "Whisper, local", False],
            ["Language model", "Cloud + local Gemma", False],
            ["Mail monitor", "Watching", False],
            ["Security", "Locked" if locked else ("Unlocked" if enabled else "No password"), locked or not enabled],
        ])
        self.set_state(self._resting_state())
        if locked:
            self.ask_for_password()
        else:
            self.emit("reply", {"text": f"{self._greeting()}, {self.user}. All systems are online."})
        for target in (self._network_check, self._voice_loop, self._command_loop, self._watch):
            threading.Thread(target=target, daemon=True).start()
        threading.Thread(target=self._start_services, daemon=True).start()

    @staticmethod
    def _greeting():
        hour = datetime.datetime.now().hour
        return "Good morning" if hour < 12 else ("Good afternoon" if hour < 17 else "Good evening")

    def _start_services(self):
        """Background services, the same as the classic window starts."""
        try:
            from automation import tools

            tools.set_notifier(self.notify)
            from automation import presence
            from brain import tasks

            tasks.configure(self.notify, presence.is_away)
            from brain import jobs

            jobs.configure(self.notify, presence.is_away)
            resumed = jobs.resume()  # jobs still running when Jarvis closed carry on
            if resumed:
                print(f"[Jobs] Resumed {resumed} job(s).")
            from brain import agent, routines

            agent.step_listener = self._on_step
            agent.ack_listener = self._on_ack

            def run_routine(request):
                tasks.start(f"Routine: {request}", lambda cancel: agent.handle(request, "routine", allow_background=False))

            routines.start(run_routine)
            from brain import llm, offline

            llm.keep_history_between_runs()

            def run_queued(request, source):
                tasks.start(f"Queued: {request}", lambda cancel: agent.handle(request, source, allow_background=False))

            offline.start_watcher(llm.is_online, run_queued)
            from brain import local_model

            local_model.start_preloader(llm.is_online)  # load Gemma as soon as the internet drops
            restored = tools.restore_reminders()
            if restored:
                print(f"[Schedule] Restored {restored} reminder(s) for upcoming events.")
        except Exception as exc:
            print(f"[Schedule] Couldn't restore reminders: {exc}")

        try:
            from automation import tools
            from brain import persona
            from mouth import speaker as speaker_module

            if hasattr(speaker_module, "warm_cache"):
                speaker_module.warm_cache([
                    *persona.wake_replies(tools.user_name()), *persona.FILLERS, "Toggled play and pause.", "Toggled mute.", "Sent.",
                    "Okay, I won't send it.", "Okay.", "Closed the tab.", "Skipping to the next track.", "Email sent.",
                ])
        except Exception:
            pass

        self.mail_watcher = None
        try:
            from automation import mail

            self.mail_watcher = mail.MailWatcher(self.notify)
            self.mail_watcher.start()
        except Exception as exc:
            print(f"[Mail] Background mail check disabled: {exc}")

    # ------------------------------------------------------------ behaviour
    def notify(self, message):
        """Shows and speaks a message that didn't come from a command (e.g. a reminder)."""
        if self.security is not None and self.security.is_locked():
            self.security.hold_message(message)
            message = "You have a new notification. Unlock me to hear it."
        print(f"[Jarvis] {message}")
        self.emit("reply", {"text": message})
        threading.Thread(target=self._say, args=(message,), daemon=True).start()

    def ask_for_password(self):
        message = "Jarvis is locked. Please say the password, or type it below."
        wake_up = getattr(self.listener, "wake_up", None)
        if wake_up:
            wake_up()
        self.emit("reply", {"text": message})
        threading.Thread(target=self._say, args=(message,), daemon=True).start()

    def submit(self, text):
        text = text.strip()
        if not text:
            return
        # While Jarvis reads something long (an essay), the command loop is busy speaking, so "stop" is
        # handled here at once instead of waiting in the queue until the reading ends.
        self._take_input("typed", text)

    def _take_input(self, source, text):
        """Anything new from the user cuts Jarvis off: it stops talking, drops the reply it was still
        working on, and answers this instead. A bare "stop" just silences it."""
        interrupted = self.interrupt()
        if interrupted and " ".join(text.lower().strip(" .!?").split()) in STOP_WORDS:
            shown = self.security.hide(text) if self.security is not None else text
            self.emit("user", {"text": shown, "via": source})
            return
        self.commands.put((source, text))

    def interrupt(self):
        """Stops the current speech and abandons the command in progress. True if there was either."""
        stopped = self.stop_speaking()
        with self._job_lock:
            job = self.current_job
            cancelled = job is not None and not job.cancel.is_set()
            if cancelled:
                job.cancel.set()
                self._release(job)
        if cancelled and not stopped:
            print("[Jarvis] Interrupted; dropping the reply in progress.")
            self.emit("thinking", False)
        return stopped or cancelled

    def on_barge_in(self, event):
        """From the listener while Jarvis speaks: "start" = someone may be talking over Jarvis, "cancel" =
        it was noise or echo, "confirm" = real words (the command itself arrives through listen())."""
        speaker = self._speaker_module()
        if event == "start":
            if speaker is not None and hasattr(speaker, "duck"):
                speaker.duck()
        elif event == "cancel":
            if speaker is not None and hasattr(speaker, "unduck"):
                speaker.unduck()
        elif event == "confirm":
            if self.stop_speaking():
                try:
                    from brain import profile

                    profile.note_cut_off()  # talked over: a hint to keep replies shorter
                except Exception:
                    pass

    def _speaker_module(self):
        if hasattr(self.speak, "duck"):
            return self.speak
        try:
            from mouth import speaker

            return speaker
        except Exception:
            return None

    def stop_speaking(self):
        """Cuts off the current speech. Returns True if Jarvis was speaking."""
        if self.state != "speaking" and not self._speaking:
            return False
        stop = getattr(self.speak, "stop", None)
        if stop is None:
            try:
                from mouth import speaker

                stop = speaker.stop
            except Exception:
                return False
        try:
            stop()
        except Exception as exc:
            print(f"[Speech] Couldn't stop speaking: {exc}")
            return False
        print("[Speech] Stopped speaking.")
        return True

    def _change_busy(self, delta):
        with self._busy_lock:
            self.busy += delta
            busy = self.busy > 0
        set_busy = getattr(self.listener, "set_busy", None)
        if set_busy and delta:
            try:
                set_busy(busy)
            except Exception:
                pass

    def _release(self, job):
        """Stops counting a job as busy (once), so an interrupted one doesn't keep the orb "thinking"."""
        with self._busy_lock:
            if not job.counted:
                return
            job.counted = False
        self._change_busy(-1)

    def _say(self, text, job=None):
        """Speaks, telling the listener so it holds Jarvis's own voice to a stricter bar (barge-in)."""
        set_muted = getattr(self.listener, "set_muted", None)
        with self.speech_lock:
            if job is not None and job.cancel.is_set():
                return  # the user moved on while this waited its turn
            self._change_busy(1)
            self.set_state("speaking")
            if set_muted:
                set_muted(True)
            self._speaking = True
            try:
                self.speak(text)
            finally:
                self._speaking = False
                if set_muted:
                    time.sleep(0.3)
                    set_muted(False)
                self._change_busy(-1)

    def _filler(self, job):
        """A spoken request that the AI is slow to answer gets a short "one sec", like a person would say,
        instead of seconds of silence. Voice only: when typing, the window already shows it's working."""
        deadline = time.time() + FILLER_DELAY
        while time.time() < deadline:
            if job.answered.is_set() or job.planned.is_set() or job.cancel.is_set():
                return
            time.sleep(0.05)
        try:
            from brain import persona

            self._say(persona.filler(), job)
        except Exception as exc:
            print(f"[Speech] {exc}")

    def _on_ack(self, text):
        """The agent is about to work on something. If it takes more than a moment, say so, the way a person
        says "on it" instead of going quiet; quick actions just give their result."""
        job = self.current_job
        if job is None or threading.current_thread() is not job.thread:
            return
        job.planned.set()

        def later():
            if job.answered.wait(ACK_DELAY) or job.cancel.is_set():
                return
            job.acknowledged = text
            self.emit("reply", {"text": text, "interim": True})
            try:
                self._say(text, job)
            except Exception as exc:
                print(f"[Speech] {exc}")

        threading.Thread(target=later, daemon=True).start()

    def _on_step(self, tool, args, status):
        job = self.current_job
        if job is None or threading.current_thread() is not job.thread or job.cancel.is_set():
            return  # a background task; its progress shows in the tasks panel instead
        self.emit("step", {"label": step_label(tool, args), "status": status})

    def _resting_state(self):
        if self.error_text:
            return "error"
        if self.security is not None and self.security.is_locked():
            return "locked"
        is_transcribing = getattr(self.listener, "is_transcribing", None)
        if is_transcribing and is_transcribing():
            return "thinking"  # heard you; writing your words out
        is_awake = getattr(self.listener, "is_awake", None)
        if is_awake and is_awake():
            return "listening"
        return "idle"

    # ------------------------------------------------------------ threads
    def _voice_loop(self):
        set_barge_in = getattr(self.listener, "set_barge_in", None)
        speaker = self._speaker_module()
        if set_barge_in and speaker is not None:
            set_barge_in(self.on_barge_in, getattr(speaker, "playback_level", None),
                         getattr(speaker, "current_text", None))
        while self.running:
            try:
                text = self.listener.listen()
                self.error_text = ""
                if text:
                    self._take_input("voice", text)
            except Exception as exc:
                self.error_text = str(exc)[:80]
                time.sleep(1)

    def _network_check(self):
        while self.running:
            try:
                socket.create_connection(("8.8.8.8", 53), timeout=2).close()
                self.online = True
            except OSError:
                self.online = False
            time.sleep(15)

    def _command_loop(self):
        """Starts each command on its own thread, so a newer one never waits behind one the user cut off."""
        self.command_thread = threading.current_thread()
        while self.running:
            try:
                source, text = self.commands.get(timeout=0.2)
            except queue.Empty:
                continue
            job = Job(source, text)
            job.thread = threading.Thread(target=self._run_job, args=(job,), daemon=True)
            with self._job_lock:
                self.current_job = job
                job.counted = True
            self._change_busy(1)
            job.thread.start()

    def _run_job(self, job):
        source, text = job.source, job.text
        is_control = text in ("WAKE_SIGNAL_CONFIRMED", "SLEEP_SIGNAL_CONFIRMED")
        if not is_control:
            shown = self.security.hide(text) if self.security is not None else text
            self.emit("user", {"text": shown, "via": source})
        self.set_state("thinking")
        if not is_control:
            self.emit("thinking", True)

        try:
            from brain import agent

            agent.set_cancel_event(job.cancel)
        except Exception:
            pass
        if source == "voice" and not is_control:
            threading.Thread(target=self._filler, args=(job,), daemon=True).start()
        try:
            response, should_close = self.handle_command(text, source=source)
        except Exception as exc:
            response, should_close = f"Sorry, {self.user}, something went wrong there: {exc}", False
        job.answered.set()

        if job.cancel.is_set():
            if response:
                print(f"[Jarvis] (interrupted, not said) {response}")
            return  # interrupt() already released it

        if response and same_words(response, job.acknowledged):
            self.emit("thinking", False)  # already said it while working; don't repeat it
        elif response:
            print(f"[Jarvis] {response}")
            self.emit("reply", {"text": response})
            try:
                self._say(response, job)
            except Exception as exc:
                print(f"[Speech] {exc}")
        elif not is_control:
            self.emit("thinking", False)
        if not is_control:
            self.commands_done += 1

        with self._job_lock:
            self._release(job)
        if should_close and not job.cancel.is_set():
            time.sleep(0.8)
            self.close()

    def _watch(self):
        """Keeps the orb, status pills, tasks and memory panels up to date."""
        last_status = 0.0
        while self.running:
            if self.busy <= 0:
                self.set_state(self._resting_state())
            now = time.time()
            if now - last_status >= 1.0:
                last_status = now
                self.emit("status", self._status())
                self._push_tasks()
                self._push_jobs()
                self._push_memory()
            time.sleep(0.15)

    def _status(self):
        status = {"online": self.online, "cmds": self.commands_done, "user": self.user}
        if self.security is None or not self.security.enabled():
            status["locked"] = "off"
        else:
            status["locked"] = bool(self.security.is_locked())
        if self.online is False:
            try:
                from brain import llm

                status["model"] = "Gemma 4 · local" if llm.offline_ai_available() else "Offline rules"
            except Exception:
                status["model"] = "Offline"
        elif self.online:
            status["model"] = "Cloud AI"
        try:
            import psutil

            status["cpu"] = psutil.cpu_percent()
            status["ram"] = psutil.virtual_memory().percent
            battery = psutil.sensors_battery()
            status["battery"] = (
                {"percent": round(battery.percent), "plugged": bool(battery.power_plugged)} if battery else None
            )
        except Exception:
            pass
        return status

    def _push_tasks(self):
        try:
            from brain import tasks

            current = tasks.snapshot()
        except Exception:
            return
        if current != self._last_tasks:
            self._last_tasks = current
            self.emit("tasks", current)

    def _push_jobs(self):
        locked = self.security is not None and self.security.is_locked()
        try:
            from brain import jobs

            current = ([], []) if locked else (jobs.snapshot(), jobs.reviews_snapshot())
        except Exception:
            return
        if current != getattr(self, "_last_jobs", None):
            self._last_jobs = current
            self.emit("jobs", current[0])
            self.emit("reviews", current[1])

    def _push_memory(self):
        locked = self.security is not None and self.security.is_locked()
        try:
            from brain import memory

            path = memory.memory_path()
            stamp = (locked, path.stat().st_mtime if path.exists() else None)
            if stamp == self._memory_stamp:
                return
            self._memory_stamp = stamp
            facts = [] if locked else memory.load()  # keep what Jarvis knows private while locked
        except Exception:
            return
        self.emit("memory", [{"text": str(f.get("text", "")), "added": str(f.get("added", ""))} for f in facts])

    # ------------------------------------------------------------ window
    def close(self, destroy=True):
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self.running = False
        try:  # go quiet at once; shutting down (unloading the local model) can take a few seconds
            stop = getattr(self.speak, "stop", None)
            if stop is None:
                from mouth import speaker

                stop = speaker.stop
            stop()
        except Exception:
            pass
        try:
            from brain import agent

            agent.step_listener = None
            agent.ack_listener = None
        except Exception:
            pass
        if getattr(self, "mail_watcher", None):
            self.mail_watcher.stop()
        try:
            from automation import camera

            camera.stop()
        except Exception:
            pass
        if destroy and self.window is not None:
            try:
                self.window.destroy()
            except Exception:
                pass


def available():
    """True when pywebview is installed and the user hasn't asked for the classic window."""
    if os.getenv("JARVIS_UI", "").strip().lower() in {"classic", "tk", "old"}:
        return False
    try:
        import webview  # noqa: F401
    except ImportError:
        return False
    return (WEB_DIR / "index.html").exists()


def run_ui(handle_command, listener, speak):
    import webview

    app = JarvisApp(handle_command, listener, speak)
    width, height = 1280, 800
    try:  # fit smaller (or scaled) screens instead of running off the edge
        screen = webview.screens[0]
        width, height = min(width, int(screen.width * 0.92)), min(height, int(screen.height * 0.88))
    except Exception:
        pass
    window = webview.create_window(
        "Jarvis", url=str(WEB_DIR / "index.html"), js_api=JarvisBridge(app),
        width=width, height=height, min_size=(960, 640), background_color="#010812",
    )
    app.window = window
    window.events.closed += lambda: app.close(destroy=False)
    webview.start(debug=os.getenv("JARVIS_UI_DEBUG", "").strip() == "1")
    app.close(destroy=False)
