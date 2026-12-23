import base64
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

from brain import local_model


DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_XAI_MODEL = "grok-4.7"
DEFAULT_OPENROUTER_MODEL = "x-ai/grok-4.7"
OPENAI_COMPATIBLE_PROVIDERS = {
    "openrouter": {
        "key_env": "OPENROUTER_API_KEY",
        "model_env": "JARVIS_OPENROUTER_MODEL",
        "default_model": DEFAULT_OPENROUTER_MODEL,
        "endpoint": "https://openrouter.ai/api/v1/chat/completions",
        "probe_url": "https://openrouter.ai",
    },
    "xai": {
        "key_env": "XAI_API_KEY",
        "model_env": "JARVIS_XAI_MODEL",
        "default_model": DEFAULT_XAI_MODEL,
        "endpoint": "https://api.x.ai/v1/chat/completions",
        "probe_url": "https://api.x.ai",
    },
}
SUPPORTED_CLOUD_PROVIDERS = ("openrouter", "xai", "gemini")
CONVERSATION_HISTORY = []
MAX_HISTORY_MESSAGES = 12  # six exchanges: enough to follow a conversation naturally
CACHE_TTL_SECONDS = 600
CACHE_MAX_ENTRIES = 128


def _int_env(name, default):
    try:
        return max(64, int(os.getenv(name, "").strip() or default))
    except ValueError:
        return default


# 160 tokens was too small: Gemini 3.x "thinking" tokens count against this budget,
# which produced empty or cut-off replies. Override with JARVIS_MAX_TOKENS if needed.
CHAT_MAX_TOKENS = _int_env("JARVIS_MAX_TOKENS", 1024)
LONG_TEXT_MAX_TOKENS = _int_env("JARVIS_LONG_TEXT_MAX_TOKENS", 2048)
SYSTEM_PROMPT = (
    "You are Jarvis, a capable personal desktop assistant. Be confident, clear, warm, and "
    "practical, with subtle wit when appropriate. Address the user as Sarthak. Listen to the "
    "user's intent, use recent conversation context, and ask one concise clarifying question "
    "when needed. Be honest about uncertainty and never claim an action succeeded unless the "
    "app confirms it. Keep ordinary replies concise, but provide detail when asked."
)

logger = logging.getLogger(__name__)


_REACHABILITY = {}  # provider -> (reachable, checked_at)


def is_internet_available(provider="gemini"):
    """Checks whether the provider's host is reachable, remembering the answer briefly
    (60 s when online, 15 s when offline) so every request doesn't pay for a network check."""
    cached = _REACHABILITY.get(provider)
    if cached and time.time() - cached[1] < (60 if cached[0] else 15):
        return cached[0]
    reachable = _probe(provider)
    _REACHABILITY[provider] = (reachable, time.time())
    return reachable


def mark_unreachable(provider):
    _REACHABILITY[provider] = (False, time.time())


def _probe(provider):
    if provider in OPENAI_COMPATIBLE_PROVIDERS:
        probe_url = OPENAI_COMPATIBLE_PROVIDERS[provider]["probe_url"]
    else:
        probe_url = "https://generativelanguage.googleapis.com"
    try:
        with urllib.request.urlopen(probe_url, timeout=2) as response:
            return response.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def get_cloud_provider_candidates():
    """Returns configured cloud providers in deterministic priority order."""
    configured_choice = os.getenv("JARVIS_CLOUD_PROVIDER", "auto").strip().lower() or "auto"
    if configured_choice != "auto" and configured_choice not in SUPPORTED_CLOUD_PROVIDERS:
        logger.warning("Unsupported JARVIS_CLOUD_PROVIDER value: %s", configured_choice)
        return []

    providers = [configured_choice] if configured_choice != "auto" else SUPPORTED_CLOUD_PROVIDERS
    ready = []
    for provider in providers:
        key_name = (
            OPENAI_COMPATIBLE_PROVIDERS[provider]["key_env"]
            if provider in OPENAI_COMPATIBLE_PROVIDERS
            else "JARVIS_GEMINI_API_KEY"
        )
        if os.getenv(key_name, "").strip():
            ready.append(provider)
        elif configured_choice == provider:
            logger.warning("%s is selected, but %s is not configured.", provider, key_name)
    return ready


# The "smart" model for requests that need real thinking (brain/router.py decides). Empty = use the normal one.
DEFAULT_GEMINI_SMART_MODEL = "gemini-flash-latest"
SMART_MODEL_ENV = {
    "gemini": "JARVIS_GEMINI_SMART_MODEL",
    "openrouter": "JARVIS_OPENROUTER_SMART_MODEL",
    "xai": "JARVIS_XAI_SMART_MODEL",
}


SMART_MAX_TOKENS = _int_env("JARVIS_SMART_MAX_TOKENS", 4096)
SMART_TIMEOUT = 25


def get_smart_model(provider):
    """The provider's stronger model, or None when it has none set (or it's the same as the normal one)."""
    default = DEFAULT_GEMINI_SMART_MODEL if provider == "gemini" else ""
    smart = os.getenv(SMART_MODEL_ENV.get(provider, ""), default).strip()
    return smart if smart and smart != get_cloud_model(provider) else None


def get_cloud_model(provider):
    if provider in OPENAI_COMPATIBLE_PROVIDERS:
        config = OPENAI_COMPATIBLE_PROVIDERS[provider]
        return os.getenv(config["model_env"], config["default_model"]).strip() or config["default_model"]
    return os.getenv("JARVIS_GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL


def _cache_key(provider, model_name, messages):
    cache_input = json.dumps(
        {
            "provider": provider,
            "model": model_name,
            "system_prompt": SYSTEM_PROMPT,
            "messages": messages,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(cache_input.encode("utf-8")).hexdigest()


def _open_cache_database():
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        cache_directory = os.path.join(local_app_data, "JarvisAssistant")
    else:
        cache_directory = os.path.join(os.path.expanduser("~"), ".cache", "jarvis_assistant")
    os.makedirs(cache_directory, exist_ok=True)
    database_path = os.path.join(cache_directory, "llm_responses.sqlite3")

    connection = sqlite3.connect(database_path, timeout=2)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS response_cache (
            cache_key TEXT PRIMARY KEY,
            response TEXT NOT NULL,
            expires_at REAL NOT NULL,
            accessed_at REAL NOT NULL
        )
        """
    )
    connection.commit()
    return connection


def _get_cached_response(key):
    now = time.time()
    try:
        with closing(_open_cache_database()) as connection:
            with connection:
                row = connection.execute(
                    "SELECT response, expires_at FROM response_cache WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    return None
                response, expires_at = row
                if expires_at <= now:
                    connection.execute("DELETE FROM response_cache WHERE cache_key = ?", (key,))
                    return None
                connection.execute(
                    "UPDATE response_cache SET accessed_at = ? WHERE cache_key = ?",
                    (now, key),
                )
                return response
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Could not read the Jarvis response cache: %s", exc)
        return None


def _cache_response(key, response):
    now = time.time()
    try:
        with closing(_open_cache_database()) as connection:
            with connection:
                connection.execute(
                    """
                    INSERT OR REPLACE INTO response_cache
                        (cache_key, response, expires_at, accessed_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (key, response, now + CACHE_TTL_SECONDS, now),
                )
                connection.execute("DELETE FROM response_cache WHERE expires_at <= ?", (now,))
                connection.execute(
                    """
                    DELETE FROM response_cache
                    WHERE cache_key IN (
                        SELECT cache_key FROM response_cache
                        ORDER BY accessed_at DESC
                        LIMIT -1 OFFSET ?
                    )
                    """,
                    (CACHE_MAX_ENTRIES,),
                )
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Could not write the Jarvis response cache: %s", exc)


def _chat_prompt(user_query=None):
    try:
        from brain import persona

        return persona.chat_prompt(user_query)
    except Exception:  # never let a memory/persona problem stop a reply
        return SYSTEM_PROMPT


_history_path = None  # set by keep_history_between_runs(); tests leave it off


def keep_history_between_runs(path=None):
    """Loads the last conversation turns saved by the previous run and saves new ones as they happen."""
    global _history_path
    _history_path = Path(path) if path else Path(__file__).resolve().parent.parent / "jarvis_history.json"
    try:
        saved = json.loads(_history_path.read_text(encoding="utf-8"))
        turns = [t for t in saved if isinstance(t, dict) and t.get("role") in {"user", "assistant"}
                 and isinstance(t.get("content"), str)]
        CONVERSATION_HISTORY[:] = turns[-MAX_HISTORY_MESSAGES:]
    except (OSError, ValueError, TypeError):
        pass


def _save_history():
    if _history_path is None:
        return
    try:
        _history_path.write_text(json.dumps(CONVERSATION_HISTORY[-MAX_HISTORY_MESSAGES:], ensure_ascii=False),
                                 encoding="utf-8")
    except OSError as exc:
        logger.warning("Couldn't save conversation history: %s", exc)


def _record_response(user_query, content):
    CONVERSATION_HISTORY.extend([
        {"role": "user", "content": user_query},
        {"role": "assistant", "content": content},
    ])
    del CONVERSATION_HISTORY[:-MAX_HISTORY_MESSAGES]
    _save_history()


GEMINI_EMPTY_PREFIX = "Gemini returned an empty response"


def _request_gemini(messages, system_prompt=None, max_tokens=None, json_mode=False, model=None, timeout=20):
    api_key = os.getenv("JARVIS_GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("JARVIS_GEMINI_API_KEY is not configured.")

    model_name = model or os.getenv("JARVIS_GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
    if not model_name:
        model_name = DEFAULT_GEMINI_MODEL

    contents = []
    for message in messages:
        parts = [{"text": message["content"]}]
        for mime_type, data in message.get("images") or ():
            parts.append({"inline_data": {"mime_type": mime_type, "data": base64.b64encode(data).decode("ascii")}})
        contents.append({
            "role": "model" if message["role"] == "assistant" else "user",
            "parts": parts,
        })

    generation_config = {
        "maxOutputTokens": max_tokens or CHAT_MAX_TOKENS,
        "temperature": 0.7,
    }
    if json_mode:
        generation_config["responseMimeType"] = "application/json"
    thinking_level = os.getenv("JARVIS_GEMINI_THINKING_LEVEL", "").strip()
    if thinking_level:
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt or SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": generation_config,
        # Jarvis's planner prompt lists tools in plain text. Without this, Gemini sometimes tries a native
        # function call instead of writing JSON and returns nothing (finishReason=MALFORMED_FUNCTION_CALL).
        "toolConfig": {"functionCallingConfig": {"mode": "NONE"}},
    }
    model_path = urllib.parse.quote(model_name, safe=".-_")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_path}:generateContent"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace").strip()
        if error_body:
            raise RuntimeError(
                f"Gemini API returned HTTP {exc.code}: {error_body[:400]}"
            ) from exc
        raise RuntimeError(f"Gemini API returned HTTP {exc.code}.") from exc

    candidates = response_data.get("candidates", [])
    if not candidates:
        raise RuntimeError("Gemini returned no response candidates.")
    parts = candidates[0].get("content", {}).get("parts", [])
    content = "".join(part.get("text", "") for part in parts).strip()
    if not content:
        finish_reason = candidates[0].get("finishReason", "unknown")
        raise RuntimeError(
            f"{GEMINI_EMPTY_PREFIX} (finishReason={finish_reason}). "
            "If this says MAX_TOKENS, raise JARVIS_MAX_TOKENS."
        )
    return model_name, content


def _request_openai_compatible(provider, messages, system_prompt=None, max_tokens=None, json_mode=False,
                               model=None, timeout=20):
    config = OPENAI_COMPATIBLE_PROVIDERS[provider]
    model_name = model or get_cloud_model(provider)
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_prompt or SYSTEM_PROMPT},
            *messages,
        ],
        "max_tokens": max_tokens or CHAT_MAX_TOKENS,
        "temperature": 0.7,
    }
    request = urllib.request.Request(
        config["endpoint"],
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {os.environ[config['key_env']].strip()}",
            "Content-Type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace").strip()
        if error_body:
            raise RuntimeError(
                f"{provider} API returned HTTP {exc.code}: {error_body[:400]}"
            ) from exc
        raise RuntimeError(f"{provider} API returned HTTP {exc.code}.") from exc

    choices = response_data.get("choices", [])
    if not choices:
        raise RuntimeError(f"{provider} returned no response choices.")
    content = choices[0].get("message", {}).get("content", "")
    if isinstance(content, list):
        content = "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict)
        )
    content = content.strip() if isinstance(content, str) else ""
    if not content:
        raise RuntimeError(f"{provider} returned an empty response.")
    return model_name, content


def brain(user_query):
    """Uses a configured online provider when reachable, otherwise says Jarvis is offline."""
    messages = [
        *CONVERSATION_HISTORY[-MAX_HISTORY_MESSAGES:],
        {"role": "user", "content": user_query},
    ]

    for provider in get_cloud_provider_candidates():
        if not is_internet_available(provider):
            continue
        try:
            model_name = get_cloud_model(provider)
            key = _cache_key(provider, model_name, messages)
            content = _get_cached_response(key)
            if content is None:
                if provider == "gemini":
                    model_name, content = _request_gemini(messages, _chat_prompt(user_query))
                else:
                    model_name, content = _request_openai_compatible(provider, messages, _chat_prompt(user_query))
                key = _cache_key(provider, model_name, messages)
                _cache_response(key, content)
            print(f"[LLM] Online mode: answered by {provider} ({model_name})")
            _record_response(user_query, content)
            return content
        except Exception as exc:
            logger.warning("%s request failed; trying the next available provider: %s", provider, exc)

    if local_model.available():
        try:
            content = local_model.chat(messages, _chat_prompt(user_query), CHAT_MAX_TOKENS)
            _record_response(user_query, content)
            return content
        except local_model.LocalModelError as exc:
            logger.warning("Local model failed: %s", exc)
    _announce_offline()
    return offline_message()


OFFLINE_PREFIX = "I'm offline"


def offline_message():
    """What Jarvis says when a request needs a cloud model it can't reach."""
    if get_cloud_provider_candidates():
        return f"{OFFLINE_PREFIX}, so I can't think that one through right now. Laptop commands still work."
    return ("No AI provider is set up. Add JARVIS_GEMINI_API_KEY to .env so I can handle requests that "
            "need thinking. Laptop commands still work.")


def offline_ai_available():
    """True when the local model can take requests."""
    return local_model.available()


def is_online():
    """True when at least one configured cloud provider is reachable."""
    return any(is_internet_available(provider) for provider in get_cloud_provider_candidates())


LOCAL_MODEL_FAILURE_PREFIXES = (OFFLINE_PREFIX, "No AI provider is set up")


def _announce_offline():
    hint = local_model.setup_hint()
    if get_cloud_provider_candidates():
        print("[LLM] Offline: no cloud provider is reachable." + (f" {hint}" if hint else ""))
    else:
        print("[LLM] No cloud API key configured." + (f" {hint}" if hint else ""))


def _with_retry(request, provider, others_available=False):
    """Retries once when a cloud provider is briefly overloaded (HTTP 503).

    If another cloud provider is configured, skip the retry and move on at once:
    a second try at a busy server is usually just as slow.
    """
    try:
        return request()
    except RuntimeError as exc:
        if "HTTP 503" not in str(exc) and "HTTP 429" not in str(exc):
            raise
        if others_available:
            print(f"[LLM] {provider} is busy; switching provider...")
            raise
        print(f"[LLM] {provider} is busy; retrying once...")
        time.sleep(0.5)
        return request()


def _gemini_with_backup(messages, system_prompt, max_tokens, json_mode, others):
    """When the main Gemini model is overloaded, ask a second Gemini model straight away instead of
    waiting to retry the busy one (JARVIS_GEMINI_BACKUP_MODEL, empty to turn off)."""
    backup = os.getenv("JARVIS_GEMINI_BACKUP_MODEL", "gemini-flash-latest").strip()
    try:
        return _request_gemini(messages, system_prompt, max_tokens, json_mode)
    except RuntimeError as exc:
        if str(exc).startswith(GEMINI_EMPTY_PREFIX) and "finishReason=MAX_TOKENS" not in str(exc):
            # A one-off bad answer (e.g. MALFORMED_FUNCTION_CALL): asking the same fast model again usually
            # works in a second or two, far quicker than the backup model or the local one.
            print(f"[LLM] {exc} Asking again...")
            return _request_gemini(messages, system_prompt, max_tokens, json_mode)
        busy = "HTTP 503" in str(exc) or "HTTP 429" in str(exc)
        if not busy or not backup:
            if busy:
                return _with_retry(lambda: _request_gemini(messages, system_prompt, max_tokens, json_mode),
                                   "gemini", others)
            raise
    print(f"[LLM] gemini is busy; asking {backup} instead...")
    try:
        return _request_gemini(messages, system_prompt, max_tokens, json_mode, model=backup)
    except RuntimeError as exc:
        if others:
            raise
        print(f"[LLM] {backup} didn't answer either ({str(exc)[:80]}); retrying the main model once...")
        time.sleep(0.5)
        return _request_gemini(messages, system_prompt, max_tokens, json_mode)


def complete(messages, system_prompt, max_tokens=None, json_mode=False, local_prompt=None, tier="fast"):
    """local_prompt: a shorter system prompt to use if the request falls back to the local model.
    tier: "smart" asks the provider's stronger model first (falling back to the normal one), "fast" doesn't."""
    started = time.time()
    try:
        return _complete(messages, system_prompt, max_tokens, json_mode, local_prompt, tier)
    finally:
        print(f"[Timing] language model {time.time() - started:.1f}s")


def _ask_smart(provider, messages, system_prompt, max_tokens, json_mode):
    """One try at the provider's stronger model. Returns (model, content) or None to use the normal model."""
    smart = get_smart_model(provider)
    if not smart:
        return None
    budget = max(max_tokens or CHAT_MAX_TOKENS, SMART_MAX_TOKENS)  # stronger models spend tokens thinking
    try:
        if provider == "gemini":
            return _request_gemini(messages, system_prompt, budget, json_mode, model=smart, timeout=SMART_TIMEOUT)
        return _request_openai_compatible(provider, messages, system_prompt, budget, json_mode, model=smart,
                                          timeout=SMART_TIMEOUT)
    except Exception as exc:
        # A slow or overloaded smart model is not a dead connection: use the fast model on the same provider
        # instead of marking the provider unreachable and dropping to the (much slower) local model.
        timed_out = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower() or (
            isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError))
        if (not timed_out and isinstance(exc, (urllib.error.URLError, OSError))
                and not isinstance(exc, urllib.error.HTTPError)):
            raise
        print(f"[LLM] Smart model {smart} didn't answer ({str(exc)[:80]}); using the fast one.")
        return None


_answered_by = threading.local()


def last_source():
    """Who answered this thread's latest complete() call: "cloud", "local" or None (no answer)."""
    return getattr(_answered_by, "source", None)


def _complete(messages, system_prompt, max_tokens=None, json_mode=False, local_prompt=None, tier="fast"):
    """Sends messages to the first working cloud provider, then the local model (Gemma 4 via Ollama).

    Returns (content, ok). When ok is False, content is a user-facing error message.
    No caching and no conversation-history update: callers decide what to remember.
    """
    _answered_by.source = None
    candidates = get_cloud_provider_candidates()
    tried = False
    for index, provider in enumerate(candidates):
        if not is_internet_available(provider):
            continue
        tried = True
        others = index < len(candidates) - 1
        try:
            answered = _ask_smart(provider, messages, system_prompt, max_tokens, json_mode) if tier == "smart" else None
            if answered is not None:
                model_name, content = answered
                print(f"[LLM] Online mode (smart): answered by {provider} ({model_name})")
                _answered_by.source = "cloud"
                return content, True
            if provider == "gemini":
                model_name, content = _gemini_with_backup(messages, system_prompt, max_tokens, json_mode, others)
            else:
                model_name, content = _with_retry(
                    lambda: _request_openai_compatible(provider, messages, system_prompt, max_tokens, json_mode),
                    provider, others)
            print(f"[LLM] Online mode: answered by {provider} ({model_name})")
            _answered_by.source = "cloud"
            return content, True
        except Exception as exc:
            if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)) and not isinstance(exc, urllib.error.HTTPError):
                mark_unreachable(provider)
            logger.warning("%s request failed; trying the next available provider: %s", provider, exc)

    if local_model.available():
        try:
            content = local_model.chat(messages, local_prompt or system_prompt, max_tokens or CHAT_MAX_TOKENS, json_mode)
            print(f"[LLM] Offline mode: answered by local {local_model.model_name()}")
            _answered_by.source = "local"
            return content, True
        except local_model.LocalModelError as exc:
            logger.warning("Local model failed: %s", exc)
    if tried:
        return "The AI service didn't answer just now. Please try again in a moment.", False
    _announce_offline()
    return offline_message(), False


def generate_text(instruction, max_tokens=None):
    """One-off long-form writing (essays, email bodies) without touching chat history."""
    writer_prompt = (
        "You are a skilled writer working for the user's desktop assistant. Follow the "
        "instruction exactly. Return only the requested text: no preface, no markdown "
        "fences, no notes about what you wrote."
    )
    content, ok = complete(
        [{"role": "user", "content": instruction}],
        writer_prompt,
        max_tokens=max_tokens or LONG_TEXT_MAX_TOKENS,
    )
    if not ok:
        raise RuntimeError(content)
    return content.strip()


def look_at_image(question, image_bytes, mime_type="image/png"):
    """Asks Gemini (or the local Gemma 4 offline) about a picture. Raises RuntimeError when neither is available."""
    prompt = ("You are looking at a screenshot of the user's Windows screen for their voice assistant. Answer "
              "the question in one to three short spoken sentences, no markdown. Name buttons and fields "
              "exactly as written on screen.")
    message = {"role": "user", "content": question, "images": [(mime_type, image_bytes)]}
    if os.getenv("JARVIS_GEMINI_API_KEY", "").strip() and is_internet_available("gemini"):
        _, content = _gemini_with_backup([message], prompt, CHAT_MAX_TOKENS, False, False)
        return content.strip()
    if local_model.available():
        try:
            return local_model.chat([message], prompt, CHAT_MAX_TOKENS).strip()
        except local_model.LocalModelError as exc:
            raise RuntimeError(str(exc)) from exc
    raise RuntimeError("Looking at the screen needs the internet or the local model.")


def remember_exchange(user_query, reply):
    """Adds an exchange handled outside brain() to the shared conversation history."""
    if user_query and reply:
        _record_response(user_query, reply)

