"""Sign-in (OAuth) for connected services, the same way Claude's connectors sign in.

When a service such as Notion or Linear needs you to sign in, Jarvis opens the service's own
sign-in page in your browser. After you approve, the browser comes back to a small one-time page
on this laptop (http://localhost:33418/callback by default), Jarvis takes the code from it and
keeps the access token in jarvis_mcp_tokens.json. On Windows that file is encrypted with your
Windows login (DPAPI), so another account on the laptop, or a copy of the file, can't use it.

Services that let any app register itself (Notion, Linear, Asana, Atlassian...) need nothing
from you. Google (Gmail, Calendar, Drive) doesn't, so you create a free OAuth client once in
Google Cloud and put its id and secret in .env; see plugins/README.md.
"""
import asyncio
import base64
import ctypes
import json
import os
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TOKENS_FILE = PROJECT_ROOT / "jarvis_mcp_tokens.json"
SIGN_IN_TIMEOUT_SECONDS = 300
_file_lock = threading.Lock()


def callback_port():
    try:
        return int(os.getenv("JARVIS_OAUTH_PORT", "33418"))
    except ValueError:
        return 33418


def redirect_uri():
    return f"http://localhost:{callback_port()}/callback"


class SignInNeeded(Exception):
    """A service needs you to sign in, but this connection attempt isn't allowed to open a browser."""


# ---------------------------------------------------------------------------
# Token file (encrypted with DPAPI on Windows)
# ---------------------------------------------------------------------------
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data, protect):
    if os.name != "nt":
        return data
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    buffer = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if not function(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("Windows could not encrypt or decrypt the saved sign-ins.")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _read_all():
    try:
        raw = TOKENS_FILE.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        if raw.startswith(b"dpapi:"):
            raw = _dpapi(base64.b64decode(raw[6:]), protect=False)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"[Connections] Saved sign-ins could not be read ({exc}); you may need to sign in again.")
        return {}


def _write_all(data):
    raw = json.dumps(data, indent=2).encode("utf-8")
    if os.name == "nt":
        raw = b"dpapi:" + base64.b64encode(_dpapi(raw, protect=True))
    TOKENS_FILE.write_bytes(raw)


def load_entry(server):
    with _file_lock:
        return dict(_read_all().get(server) or {})


def save_entry(server, **changes):
    with _file_lock:
        data = _read_all()
        entry = dict(data.get(server) or {})
        entry.update(changes)
        data[server] = entry
        _write_all(data)


def forget(server):
    with _file_lock:
        data = _read_all()
        if data.pop(server, None) is not None:
            _write_all(data)
            return True
    return False


def has_tokens(server):
    return bool(load_entry(server).get("tokens"))


class TokenStore:
    """The SDK's TokenStorage, backed by jarvis_mcp_tokens.json.

    preset_client is the OAuth client from mcp_servers.json ({"client_id", "client_secret"}) for
    services that don't let apps register themselves, such as Google.
    """

    def __init__(self, server, preset_client=None):
        self.server = server
        self.preset_client = preset_client

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken

        tokens = load_entry(self.server).get("tokens")
        return OAuthToken.model_validate(tokens) if tokens else None

    async def set_tokens(self, tokens):
        save_entry(self.server, tokens=tokens.model_dump(mode="json", exclude_none=True))

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull

        if self.preset_client and self.preset_client.get("client_id"):
            info = {
                "client_id": self.preset_client["client_id"],
                "redirect_uris": [redirect_uri()],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            }
            if self.preset_client.get("client_secret"):
                info["client_secret"] = self.preset_client["client_secret"]
                info["token_endpoint_auth_method"] = "client_secret_post"
            else:
                info["token_endpoint_auth_method"] = "none"
            return OAuthClientInformationFull.model_validate(info)
        client = load_entry(self.server).get("client")
        return OAuthClientInformationFull.model_validate(client) if client else None

    async def set_client_info(self, client_info):
        if self.preset_client and self.preset_client.get("client_id"):
            return
        save_entry(self.server, client=client_info.model_dump(mode="json", exclude_none=True))


# ---------------------------------------------------------------------------
# Browser sign-in
# ---------------------------------------------------------------------------
_DONE_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Jarvis</title>
<style>body{background:#03111c;color:#7fe7ff;font-family:Segoe UI,sans-serif;display:flex;height:100vh;
align-items:center;justify-content:center;margin:0}div{text-align:center}h1{font-weight:300;letter-spacing:.2em}
</style></head><body><div><h1>{title}</h1><p>{text}</p></div></body></html>"""


def wait_for_callback(timeout=SIGN_IN_TIMEOUT_SECONDS):
    """Serves http://localhost:<port>/callback once and returns its query parameters."""
    result = {}
    finished = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server naming)
            parsed = urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            ok = "code" in params
            page = _DONE_PAGE.replace("{title}", "CONNECTED" if ok else "SIGN-IN FAILED").replace(
                "{text}", "Jarvis has your sign-in. You can close this tab." if ok else
                f"The service said: {params.get('error_description') or params.get('error') or 'no code'}.")
            body = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            result.update(params)
            finished.set()

        def log_message(self, *args):
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", callback_port()), Handler)
    except OSError as exc:
        raise RuntimeError(f"port {callback_port()} is busy, so the sign-in can't come back to Jarvis "
                           "(set JARVIS_OAUTH_PORT in .env to another port)") from exc
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        if not finished.wait(timeout):
            raise TimeoutError("the sign-in wasn't finished within 5 minutes")
    finally:
        server.shutdown()
        server.server_close()
    if "code" not in result:
        raise RuntimeError(result.get("error_description") or result.get("error") or "the sign-in was cancelled")
    return result


def adjust_authorization_url(url, scopes=None, extra_params=None):
    """Applies the scopes and extra parameters from mcp_servers.json to the service's sign-in link."""
    if not scopes and not extra_params:
        return url
    parsed = urlparse(url)
    query = {key: values[0] for key, values in parse_qs(parsed.query, keep_blank_values=True).items()}
    if scopes:
        query["scope"] = " ".join(scopes)
    query.update(extra_params or {})
    return urlunparse(parsed._replace(query=urlencode(query)))


def make_oauth(server, url, oauth_config, interactive, on_browser_opened=None):
    """Builds the SDK's OAuthClientProvider for one service.

    interactive=False (Jarvis starting up) never opens a browser: if the saved sign-in is missing
    or expired beyond refresh, the connection stops with SignInNeeded instead.
    """
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

    oauth_config = oauth_config or {}
    scopes = oauth_config.get("scopes") or None
    preset = None
    if oauth_config.get("client_id"):
        preset = {"client_id": oauth_config["client_id"], "client_secret": oauth_config.get("client_secret")}

    metadata = OAuthClientMetadata(
        client_name="Jarvis desktop assistant",
        redirect_uris=[redirect_uri()],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="client_secret_post" if preset and preset.get("client_secret") else "none",
        scope=" ".join(scopes) if scopes else None,
    )

    async def open_browser(authorization_url):
        if not interactive:
            raise SignInNeeded(server)
        authorization_url = adjust_authorization_url(authorization_url, scopes, oauth_config.get("extra_params"))
        print(f"[Connections] Opening the browser to sign in to {server}.")
        webbrowser.open(authorization_url)
        if on_browser_opened:
            on_browser_opened()

    async def wait_for_code():
        params = await asyncio.to_thread(wait_for_callback)
        return AuthorizationCodeResult(code=params["code"], state=params.get("state"), iss=params.get("iss"))

    return OAuthClientProvider(
        server_url=url,
        client_metadata=metadata,
        storage=TokenStore(server, preset),
        redirect_handler=open_browser,
        callback_handler=wait_for_code,
    )
