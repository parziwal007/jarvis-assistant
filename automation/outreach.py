"""Things that reach the outside world for Jarvis's long jobs: publishing a site, placing a phone call.

Both are OFF until the user adds their own account keys to .env, and both only ever run from an item the
user approved in the "Awaiting your review" panel AND then confirmed by typing CONFIRM.

Publishing (Netlify, free tier works):
    NETLIFY_AUTH_TOKEN=...          a personal access token from app.netlify.com > User settings > Applications

AI phone calls (ElevenLabs Agents + a Twilio number imported into ElevenLabs):
    JARVIS_CALLS=elevenlabs
    ELEVENLABS_API_KEY=...
    ELEVENLABS_AGENT_ID=...          the voice agent that talks on the call
    ELEVENLABS_PHONE_NUMBER_ID=...   the Twilio number's id in ElevenLabs
The agent receives the business name, the site link and the script as dynamic variables
({{business_name}}, {{site_url}}, {{call_script}}). Check local telemarketing rules before turning it on.
"""
import io
import json
import os
import re
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

NETLIFY_SITES_URL = "https://api.netlify.com/api/v1/sites"
ELEVENLABS_CALL_URL = "https://api.elevenlabs.io/v1/convai/twilio/outbound-call"


class OutreachError(Exception):
    pass


def publishing_configured():
    return bool(os.getenv("NETLIFY_AUTH_TOKEN", "").strip())


def calling_configured():
    return (os.getenv("JARVIS_CALLS", "off").strip().lower() == "elevenlabs"
            and all(os.getenv(k, "").strip() for k in
                    ("ELEVENLABS_API_KEY", "ELEVENLABS_AGENT_ID", "ELEVENLABS_PHONE_NUMBER_ID")))


PREVIEW_BANNER = re.compile(r'<div class="preview">.*?</div>\s*', re.DOTALL)


def _site_zip(page):
    """The site folder as a zip, without the "preview" banner shown on the local copy."""
    folder = Path(page).parent
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in folder.rglob("*"):
            if not path.is_file():
                continue
            data = path.read_bytes()
            if path.suffix.lower() == ".html":
                data = PREVIEW_BANNER.sub("", data.decode("utf-8")).encode("utf-8")
            archive.writestr(path.relative_to(folder).as_posix(), data)
    return buffer.getvalue()


def publish_site(page):
    """Publishes the site folder to a new Netlify site. Returns its https link."""
    token = os.getenv("NETLIFY_AUTH_TOKEN", "").strip()
    if not token:
        raise OutreachError("Publishing needs a Netlify token: add NETLIFY_AUTH_TOKEN to the .env file.")
    request = urllib.request.Request(NETLIFY_SITES_URL, data=_site_zip(page), method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/zip"})
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            site = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise OutreachError(f"Netlify refused the upload ({exc.code}).") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OutreachError(f"Couldn't reach Netlify: {exc}") from exc
    return site.get("ssl_url") or site.get("url") or ""


def normalise_phone(phone, default_country=None):
    """E.164 (+91...) for calling, or "" if it doesn't look like a phone number."""
    digits = re.sub(r"[^\d+]", "", str(phone or ""))
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if digits.startswith("+"):
        return digits if 8 <= len(digits) <= 16 else ""
    country = (default_country or os.getenv("JARVIS_PHONE_COUNTRY_CODE", "91")).lstrip("+")
    digits = digits.lstrip("0")
    return f"+{country}{digits}" if 7 <= len(digits) <= 12 else ""


def place_call(phone, business_name, site_url, script):
    """Asks ElevenLabs to call the number with the user's voice agent. Returns a short status sentence."""
    if not calling_configured():
        raise OutreachError("AI calling is off. It needs an ElevenLabs agent and a Twilio number in the .env file.")
    number = normalise_phone(phone)
    if not number:
        raise OutreachError(f"{phone} doesn't look like a phone number I can dial.")
    body = {
        "agent_id": os.environ["ELEVENLABS_AGENT_ID"].strip(),
        "agent_phone_number_id": os.environ["ELEVENLABS_PHONE_NUMBER_ID"].strip(),
        "to_number": number,
        "conversation_initiation_client_data": {"dynamic_variables": {
            "business_name": business_name, "site_url": site_url or "", "call_script": script}},
    }
    request = urllib.request.Request(ELEVENLABS_CALL_URL, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"].strip(),
                                              "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raise OutreachError(f"ElevenLabs refused the call ({exc.code}).") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OutreachError(f"Couldn't reach ElevenLabs: {exc}") from exc
    if result.get("success") is False:
        raise OutreachError(result.get("message") or "ElevenLabs couldn't start the call.")
    return f"Calling {business_name} now."
