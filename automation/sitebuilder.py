"""Dev: builds a one-page website for a business, for Jarvis's long jobs (brain/jobs.py).

The language model writes the words (as JSON), and a fixed template turns them into a clean, responsive
page with no outside files, so it opens straight from disk and can be published anywhere as one file.
If the model is unavailable, the page is still built from what the map knows about the place.
"""
import html
import json
import re
from pathlib import Path
from urllib.parse import quote

THEMES = {  # kind of place -> (accent colour, dark background, hero words)
    "hotel": ("#c9a45c", "#14161c", "Stay"),
    "guest_house": ("#d08b5b", "#1a1714", "Stay"),
    "hostel": ("#5bb3d0", "#121820", "Stay"),
    "motel": ("#c9a45c", "#14161c", "Stay"),
    "restaurant": ("#e0694a", "#1c1412", "Dine"),
    "cafe": ("#b98a5e", "#1a1612", "Visit"),
    "default": ("#4fb6a8", "#111a1a", "Visit"),
}


def slug(text, fallback="site"):
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return "-".join(words)[:60] or fallback


def _copy_prompt(business, offer):
    facts = {k: business.get(k) for k in ("name", "kind", "address", "stars", "rooms", "phone", "email") if business.get(k)}
    return (
        "Write the text for a one-page website for this local business. Facts known from the map:\n"
        f"{json.dumps(facts, ensure_ascii=False)}\n"
        + (f"Extra guidance: {offer}\n" if offer else "")
        + "Return ONE JSON object and nothing else, with keys: \"tagline\" (under 10 words), \"intro\" (2 "
        "sentences), \"about\" (3-4 sentences), \"highlights\" (4 objects with \"title\" of 2-4 words and "
        "\"text\" of one sentence), \"cta\" (button text, 2-4 words). Warm, specific and honest: never invent "
        "prices, awards, reviews, room counts or facilities that aren't in the facts; describe the kind of "
        "experience a guest can expect instead."
    )


def write_copy(business, offer=""):
    """The site's words from the language model, or plain defaults when it can't answer."""
    from brain import llm

    name = business.get("name") or "Our place"
    default = {
        "tagline": f"Welcome to {name}",
        "intro": f"{name} is a friendly local {business.get('kind') or 'business'}"
                 f"{' in ' + business['address'] if business.get('address') else ''}. Get in touch and we'll take care of you.",
        "about": f"{name} welcomes guests with personal service and local know-how. Call or message us to ask "
                 "about availability and anything you need.",
        "highlights": [
            {"title": "Personal service", "text": "Talk directly to the people who run the place."},
            {"title": "Great location", "text": "Easy to find, with the neighbourhood on your doorstep."},
            {"title": "Simple booking", "text": "Call or message us and we'll confirm quickly."},
            {"title": "Local tips", "text": "Ask us where to eat, what to see and how to get around."},
        ],
        "cta": "Contact us",
    }
    try:
        content, ok = llm.complete([{"role": "user", "content": _copy_prompt(business, offer)}],
                                   "You write website copy. Answer with JSON only.", json_mode=True)
    except Exception:
        return default
    if not ok:
        return default
    match = re.search(r"\{.*\}", content or "", re.DOTALL)
    try:
        data = json.loads(match.group(0)) if match else {}
    except ValueError:
        data = {}
    copy = dict(default)
    for key in ("tagline", "intro", "about", "cta"):
        if isinstance(data.get(key), str) and data[key].strip():
            copy[key] = data[key].strip()
    if isinstance(data.get("highlights"), list):
        items = [h for h in data["highlights"] if isinstance(h, dict) and h.get("title")]
        if items:
            copy["highlights"] = items[:4]
    return copy


def render(business, copy, preview_note=""):
    """The full HTML page."""
    e = lambda value: html.escape(str(value or ""), quote=True)  # noqa: E731
    accent, background, verb = THEMES.get(business.get("kind") or "", THEMES["default"])
    name = business.get("name") or "Our place"
    phone, email, address = business.get("phone", ""), business.get("email", ""), business.get("address", "")
    tel = re.sub(r"[^\d+]", "", phone)
    whatsapp = re.sub(r"\D", "", phone)
    map_link = ""
    if business.get("lat") and business.get("lon"):
        map_link = f"https://www.openstreetmap.org/?mlat={business['lat']}&mlon={business['lon']}#map=17/{business['lat']}/{business['lon']}"
    elif address:
        map_link = "https://www.openstreetmap.org/search?query=" + quote(f"{name} {address}")
    primary = f"tel:{tel}" if tel else (f"mailto:{email}" if email else "#contact")
    highlights = "".join(
        f'<div class="card"><h3>{e(h.get("title"))}</h3><p>{e(h.get("text"))}</p></div>' for h in copy["highlights"])
    contact_rows = "".join(filter(None, [
        f'<a class="row" href="tel:{e(tel)}"><span>Call</span><b>{e(phone)}</b></a>' if tel else "",
        f'<a class="row" href="https://wa.me/{e(whatsapp)}"><span>WhatsApp</span><b>Message us</b></a>' if len(whatsapp) >= 10 else "",
        f'<a class="row" href="mailto:{e(email)}"><span>Email</span><b>{e(email)}</b></a>' if email else "",
        f'<a class="row" href="{e(map_link)}" target="_blank" rel="noopener"><span>Find us</span><b>{e(address or "Open the map")}</b></a>' if map_link else "",
    ]))
    stars = ""
    if str(business.get("stars", "")).strip()[:1].isdigit():
        stars = f'<span class="stars">{"★" * min(int(str(business["stars"])[0]), 5)}</span>'
    note = f'<div class="preview">{e(preview_note)}</div>' if preview_note else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(name)}</title>
<meta name="description" content="{e(copy['intro'])}">
<style>
:root {{ --accent: {accent}; --bg: {background}; --ink: #f4efe6; --muted: #b9b2a6; }}
* {{ box-sizing: border-box; margin: 0; }}
body {{ font-family: "Segoe UI", system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--ink); line-height: 1.6; }}
a {{ color: inherit; text-decoration: none; }}
.preview {{ background: var(--accent); color: #111; text-align: center; font-size: 13px; padding: 6px 12px; }}
header {{ min-height: 86vh; display: grid; place-items: center; text-align: center; padding: 64px 24px;
  background: radial-gradient(ellipse at 50% 0%, color-mix(in srgb, var(--accent) 28%, transparent), transparent 60%),
  linear-gradient(180deg, transparent, rgba(0,0,0,.35)); }}
.eyebrow {{ letter-spacing: .3em; text-transform: uppercase; font-size: 12px; color: var(--accent); }}
h1 {{ font-family: Georgia, "Times New Roman", serif; font-weight: 400; font-size: clamp(40px, 8vw, 84px); line-height: 1.05; margin: 18px 0; }}
.tagline {{ font-size: clamp(18px, 2.4vw, 24px); color: var(--muted); max-width: 640px; margin: 0 auto 32px; }}
.stars {{ color: var(--accent); letter-spacing: 4px; display: block; margin-bottom: 8px; }}
.btn {{ display: inline-block; padding: 14px 30px; border-radius: 999px; background: var(--accent); color: #111; font-weight: 600; }}
.btn.ghost {{ background: transparent; color: var(--ink); border: 1px solid rgba(255,255,255,.25); margin-left: 10px; }}
section {{ max-width: 1040px; margin: 0 auto; padding: 72px 24px; }}
h2 {{ font-family: Georgia, serif; font-weight: 400; font-size: 34px; margin-bottom: 16px; }}
.lead {{ color: var(--muted); font-size: 18px; max-width: 720px; }}
.cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 18px; margin-top: 32px; }}
.card {{ border: 1px solid rgba(255,255,255,.1); border-radius: 16px; padding: 24px; background: rgba(255,255,255,.03); }}
.card h3 {{ font-size: 17px; margin-bottom: 6px; color: var(--accent); }}
.card p {{ color: var(--muted); font-size: 15px; }}
.contact {{ display: grid; gap: 12px; margin-top: 24px; }}
.row {{ display: flex; justify-content: space-between; gap: 16px; padding: 18px 22px; border-radius: 14px;
  border: 1px solid rgba(255,255,255,.1); transition: border-color .2s; }}
.row:hover {{ border-color: var(--accent); }}
.row span {{ color: var(--muted); }}
footer {{ text-align: center; color: var(--muted); font-size: 13px; padding: 40px 24px; border-top: 1px solid rgba(255,255,255,.08); }}
</style>
</head>
<body>
{note}
<header>
  <div>
    {stars}<div class="eyebrow">{e(verb)} with us</div>
    <h1>{e(name)}</h1>
    <p class="tagline">{e(copy['tagline'])}</p>
    <a class="btn" href="{e(primary)}">{e(copy['cta'])}</a><a class="btn ghost" href="#about">Learn more</a>
  </div>
</header>
<section id="about">
  <h2>Welcome</h2>
  <p class="lead">{e(copy['intro'])}</p>
  <p class="lead" style="margin-top:16px">{e(copy['about'])}</p>
  <div class="cards">{highlights}</div>
</section>
<section id="contact">
  <h2>Get in touch</h2>
  <p class="lead">We'd love to hear from you.</p>
  <div class="contact">{contact_rows or '<p class="lead">Contact details coming soon.</p>'}</div>
</section>
<footer>© {e(name)}</footer>
</body>
</html>
"""


def build_site(business, folder, offer="", preview_note=""):
    """Writes folder/<slug>/index.html for the business and returns its Path."""
    target = Path(folder) / slug(business.get("name"))
    target.mkdir(parents=True, exist_ok=True)
    page = target / "index.html"
    page.write_text(render(business, write_copy(business, offer), preview_note), encoding="utf-8")
    return page
