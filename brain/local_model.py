"""Offline AI: Google's Gemma 4 running on the laptop through Ollama.

Used only when no cloud model is reachable, after the instant offline rules. The size is picked from the
laptop's memory unless JARVIS_LOCAL_MODEL is set (set it to "off" to disable):

    NVIDIA GPU with 16 GB+ VRAM, or 32 GB+ RAM -> gemma4:26b  (mixture-of-experts, ~4B active, fast)
    16 GB+ RAM or 8 GB+ VRAM                    -> gemma4:12b
    anything smaller                            -> gemma4:e4b

Gemma 4 has native tool calling and image input, so it also reads screenshots offline.
"""
import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

OLLAMA_URL = os.getenv("JARVIS_OLLAMA_URL", "http://localhost:11434").rstrip("/")
CONTEXT_TOKENS = 16384
TIMEOUT_SECONDS = 180
KEEP_ALIVE = os.getenv("JARVIS_LOCAL_KEEP_ALIVE", "60m").strip() or "60m"
_status = {"checked": 0.0, "installed": None}
_chosen = None


class LocalModelError(Exception):
    pass


def _gpu_memory_gb():
    """Total VRAM of the first NVIDIA GPU, or 0."""
    try:
        output = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=5, check=False).stdout
        return int(output.split()[0]) / 1024 if output.strip() else 0
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0


def pick_model(ram_gb=None, vram_gb=None):
    if ram_gb is None:
        import psutil

        ram_gb = psutil.virtual_memory().total / 1024 ** 3
    if vram_gb is None:
        vram_gb = _gpu_memory_gb()
    if vram_gb >= 15 or ram_gb >= 31:
        return "gemma4:26b"
    if ram_gb >= 15 or vram_gb >= 8:
        return "gemma4:12b"
    return "gemma4:e4b"


def model_name():
    """The local model to use, or None when it's turned off."""
    global _chosen
    configured = os.getenv("JARVIS_LOCAL_MODEL", "").strip()
    if configured.lower() in {"off", "none", "0", "false", "no"}:
        return None
    if configured:
        return configured
    if _chosen is None:
        _chosen = pick_model()
        print(f"[Local AI] Picked {_chosen} for this laptop (set JARVIS_LOCAL_MODEL to change).")
    return _chosen


def _installed_models():
    """Names Ollama has downloaded (cached 30 s), or None when Ollama isn't running."""
    if time.time() - _status["checked"] < 30:
        return _status["installed"]
    installed = None
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=2) as response:
            data = json.loads(response.read().decode("utf-8"))
        installed = {model.get("name", "") for model in data.get("models", [])}
    except (urllib.error.URLError, OSError, ValueError):
        installed = None
    _status.update(checked=time.time(), installed=installed)
    return installed


def _is_installed(name, installed):
    return name in installed or (":" not in name and f"{name}:latest" in installed)


def available():
    name = model_name()
    installed = _installed_models() if name else None
    return bool(name and installed is not None and _is_installed(name, installed))


def setup_hint():
    name = model_name()
    if not name:
        return ""
    installed = _installed_models()
    if installed is None:
        return f"For offline AI, install Ollama and run: ollama pull {name}"
    if not _is_installed(name, installed):
        return f"For offline AI, run: ollama pull {name}"
    return ""


def chat(messages, system_prompt, max_tokens=1024, json_mode=False):
    """Returns the model's reply text. Messages may carry "images": [(mime, bytes)]."""
    name = model_name()
    if not name:
        raise LocalModelError("The local model is turned off.")
    converted = [{"role": "system", "content": system_prompt}]
    for message in messages:
        item = {"role": message["role"], "content": message["content"]}
        if message.get("images"):
            item["images"] = [base64.b64encode(data).decode("ascii") for _, data in message["images"]]
        converted.append(item)
    payload = {
        "model": name,
        "messages": converted,
        "stream": False,
        "keep_alive": KEEP_ALIVE,
        "think": False,  # answer straight away; thinking makes offline replies much slower
        "options": {"num_predict": max_tokens, "num_ctx": CONTEXT_TOKENS, "temperature": 0.3},
    }
    if json_mode:
        payload["format"] = "json"
    request = urllib.request.Request(f"{OLLAMA_URL}/api/chat", data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")[:200]
        _status["checked"] = 0.0
        raise LocalModelError(f"The local model failed: {detail or exc.code}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        _status["checked"] = 0.0
        raise LocalModelError(f"The local model didn't answer: {exc}") from exc
    content = (data.get("message") or {}).get("content", "").strip()
    if not content:
        raise LocalModelError("The local model returned nothing.")
    return content


_primer = None  # returns the fixed opening of the offline planner prompt (set by brain/agent.py)


def set_primer(get_prompt):
    """get_prompt() -> the system prompt every offline request starts with. warm_up() feeds it to the model once,
    so Ollama already holds its KV cache and the first offline request only reads the new part."""
    global _primer
    _primer = get_prompt


def warm_up():
    """Loads the model into memory ahead of the first offline request (that first load can take a minute), and
    reads the fixed start of the planner prompt into Ollama's KV cache. keep_alive keeps both in memory, so later
    requests that start with the same prompt skip re-reading it."""
    name = model_name()
    if not name or not available():
        return False
    payload = {"model": name, "keep_alive": KEEP_ALIVE, "options": {"num_ctx": CONTEXT_TOKENS}}
    endpoint = "/api/generate"
    prefix = None
    if _primer is not None:
        try:
            prefix = _primer()
        except Exception as exc:  # a broken prompt must not stop the model loading
            print(f"[Local AI] Couldn't build the prompt to pre-read: {exc}")
    if prefix:
        # Same model, options and system prompt as chat() so Ollama reuses this cache (a different num_ctx would
        # reload the model and throw it away). One token is enough: the point is reading the prompt.
        endpoint = "/api/chat"
        payload.update(messages=[{"role": "system", "content": prefix}, {"role": "user", "content": "ready?"}],
                       stream=False, think=False)
        payload["options"].update(num_predict=1, temperature=0.3)
    request = urllib.request.Request(f"{OLLAMA_URL}{endpoint}", data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
            pass
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        print(f"[Local AI] Couldn't preload {name}: {exc}")
        return False
    print(f"[Local AI] {name} is loaded and ready for offline requests"
          + (" (planner prompt already read)." if prefix else "."))
    return True


_preloader = None


def start_preloader(is_online, interval=30):
    """When the internet drops, load the local model straight away so offline replies don't wait for it."""
    global _preloader
    if _preloader is not None or not model_name():
        return
    import threading

    def loop():
        warmed = False
        while True:
            try:
                online = is_online()
            except Exception:
                online = True
            if online:
                warmed = False
            elif not warmed:
                warmed = warm_up()
            time.sleep(interval)

    _preloader = threading.Thread(target=loop, name="jarvis-local-preload", daemon=True)
    _preloader.start()
