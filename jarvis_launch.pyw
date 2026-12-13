"""Double-click starter for Jarvis (the Desktop and Start menu shortcuts point here).

It runs main.py with pythonw, so no black console window opens. What Jarvis would have printed goes to
jarvis_mainframe.log in this folder instead. If Jarvis is already open, it brings that window to the front
rather than starting a second copy. The password lock works exactly as when you start main.py by hand.

Closing the window ends Jarvis completely: background threads, reminders and the microphone stop with the
process, the local Gemma model is unloaded from Ollama, and nothing starts Jarvis again until you click.
"""
import ctypes
import os
import runpy
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "jarvis_mainframe.log")
WINDOW_TITLES = ("Jarvis", "J.A.R.V.I.S.")
MUTEX_NAME = "Local\\JarvisAssistantSingleton"  # the same lock main.py takes


def already_running():
    if os.name != "nt":
        return False
    synchronize = 0x00100000
    handle = ctypes.windll.kernel32.OpenMutexW(synchronize, False, MUTEX_NAME)
    if handle:
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    return False


def bring_window_forward():
    """Shows and focuses the open Jarvis window. Returns True if one was found."""
    user32 = ctypes.windll.user32
    for title in WINDOW_TITLES:
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE, also un-minimizes
            user32.SetForegroundWindow(hwnd)
            return True
    return False


def send_output_to_log():
    """pythonw has no console, so print() output would vanish; keep it in a log file instead."""
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 5_000_000:
            os.replace(LOG_PATH, LOG_PATH + ".old")  # keep the log from growing forever
        log = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
    except OSError:
        log = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = log
    sys.stderr = log


def unload_local_model():
    """Frees the RAM/GPU the local Gemma model holds (Ollama otherwise keeps it loaded for 15 minutes)."""
    try:
        import json
        import urllib.request

        from brain import local_model

        url = local_model.OLLAMA_URL
        with urllib.request.urlopen(url + "/api/ps", timeout=1) as response:
            loaded = [m.get("name") or m.get("model") for m in json.load(response).get("models", [])]
        wanted = local_model.model_name()
        for name in loaded:
            if name and (name == wanted or name.split(":")[0] == wanted.split(":")[0]):
                request = urllib.request.Request(
                    url + "/api/generate", data=json.dumps({"model": name, "keep_alive": 0}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                urllib.request.urlopen(request, timeout=3).close()
                print(f"[Shutdown] Unloaded {name} from Ollama.")
    except Exception:
        pass  # no Ollama, no local model on this branch, or nothing loaded


def shut_down_fully(code=0):
    """Ends the whole process, so no leftover thread or timer keeps Jarvis running after the window closes."""
    unload_local_model()
    plugins = sys.modules.get("automation.plugins")
    if plugins is not None:
        try:
            plugins.shutdown()  # closes connected services and stops their local programs
        except Exception:
            pass
    print("[Shutdown] Jarvis has fully exited.")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


def main():
    if already_running():
        bring_window_forward()
        return
    if sys.stdout is None or os.path.basename(sys.executable).lower() == "pythonw.exe":
        send_output_to_log()
    os.chdir(HERE)
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    sys.argv = [os.path.join(HERE, "main.py")]
    code = 0
    try:
        runpy.run_path(sys.argv[0], run_name="__main__")
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 0
    except BaseException:
        print("[Crash] Jarvis stopped because of an error:\n" + traceback.format_exc())
        code = 1
    shut_down_fully(code)


if __name__ == "__main__":
    main()
