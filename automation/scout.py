"""Scout: finds places and reads the web for Jarvis's long jobs (brain/jobs.py).

Places come from OpenStreetMap: Nominatim turns "Goa" or "Indiranagar, Bangalore" into an area, and the
Overpass API lists the businesses in it with their phone, email, address and website tags. Both are free
and need no key, but they ask for a polite rate: one request at a time and a clear User-Agent.

OpenStreetMap is volunteer data, so "no website" means "no website on the map". The job double-checks
each place with a web search before Dev builds anything.
"""
import html
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "JarvisDesktopAssistant/1.0 (personal assistant; low volume)"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OVERPASS_URLS = ("https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter")
SEARCH_URL = "https://html.duckduckgo.com/html/"
MAX_PAGE_CHARS = 8000
_polite = threading.Lock()
_last_request = [0.0]

# Spoken kinds of place -> OpenStreetMap tags. Anything else is matched by name.
PLACE_TAGS = {
    "hotel": [("tourism", "hotel")],
    "motel": [("tourism", "motel")],
    "guest house": [("tourism", "guest_house")],
    "homestay": [("tourism", "guest_house")],
    "hostel": [("tourism", "hostel")],
    "resort": [("leisure", "resort"), ("tourism", "hotel")],
    "lodge": [("tourism", "hotel"), ("tourism", "guest_house")],
    "restaurant": [("amenity", "restaurant")],
    "cafe": [("amenity", "cafe")],
    "bakery": [("shop", "bakery")],
    "bar": [("amenity", "bar"), ("amenity", "pub")],
    "salon": [("shop", "hairdresser"), ("shop", "beauty")],
    "barber": [("shop", "hairdresser")],
    "gym": [("leisure", "fitness_centre")],
    "dentist": [("amenity", "dentist")],
    "clinic": [("amenity", "clinic"), ("amenity", "doctors")],
    "pharmacy": [("amenity", "pharmacy")],
    "school": [("amenity", "school")],
    "shop": [("shop", None)],
    "store": [("shop", None)],
    "garage": [("shop", "car_repair")],
    "mechanic": [("shop", "car_repair")],
}
WEBSITE_TAGS = ("website", "contact:website", "url", "contact:url", "facebook", "contact:facebook",
                "instagram", "contact:instagram")


class ScoutError(Exception):
    """Something the user should hear about (no internet, area not found)."""


def _get(url, data=None, timeout=40, accept="application/json"):
    """One polite HTTP request (at most one per second across Jarvis). Returns the body as text."""
    with _polite:
        wait = 1.0 - (time.time() - _last_request[0])
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.time()
    headers = {"User-Agent": USER_AGENT, "Accept": accept}
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read(2_000_000).decode(charset, errors="replace")


def _singular(word):
    word = word.strip().lower()
    for ending, replacement in (("ies", "y"), ("ses", "s"), ("s", "")):
        if word.endswith(ending) and len(word) > 3 and word[:-len(ending)] + replacement in PLACE_TAGS:
            return word[:-len(ending)] + replacement
    return word


def place_tags(what):
    """[(key, value)] for a kind of place, or None to match by name instead."""
    key = _singular(" ".join(str(what or "").split()))
    if key in PLACE_TAGS:
        return PLACE_TAGS[key]
    for name, tags in PLACE_TAGS.items():
        if name in key.split() or _singular(key.split()[-1] if key else "") == name:
            return tags
    return None


def geocode(area):
    """{"name", "area_id" or None, "bbox": (south, west, north, east)} for a spoken place name."""
    try:
        text = _get(NOMINATIM_URL + "?" + urllib.parse.urlencode(
            {"q": area, "format": "jsonv2", "limit": 1, "polygon_geojson": 0}))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ScoutError(f"I couldn't reach the map service to find {area}: {exc}") from exc
    results = json.loads(text or "[]")
    if not results:
        raise ScoutError(f"I couldn't find a place called {area} on the map.")
    top = results[0]
    south, north, west, east = (float(v) for v in top["boundingbox"])
    area_id = None
    if top.get("osm_type") == "relation":
        area_id = 3600000000 + int(top["osm_id"])
    elif top.get("osm_type") == "way":
        area_id = 2400000000 + int(top["osm_id"])
    return {"name": top.get("display_name", area), "area_id": area_id, "bbox": (south, west, north, east)}


def build_query(what, place, limit):
    """Overpass QL for every place of a kind inside an area (or its bounding box)."""
    tags = place_tags(what)
    if place.get("area_id"):
        scope_setup, scope = f"area(id:{place['area_id']})->.a;", "(area.a)"
    else:
        s, w, n, e = place["bbox"]
        scope_setup, scope = "", f"({s},{w},{n},{e})"
    if tags:
        filters = [f'nwr["{k}"]{scope};' if v is None else f'nwr["{k}"="{v}"]{scope};' for k, v in tags]
    else:
        word = re.sub(r'["\\]', "", str(what))[:40]
        filters = [f'nwr["name"~"{word}",i]{scope};']
    return f"[out:json][timeout:60];{scope_setup}({''.join(filters)});out center tags {int(limit) * 6};"


def _address(tags):
    parts = [tags.get("addr:housenumber"), tags.get("addr:street"), tags.get("addr:suburb"),
             tags.get("addr:city"), tags.get("addr:postcode")]
    text = ", ".join(p for p in parts if p)
    return text or tags.get("addr:full", "")


def place_from_element(element):
    tags = element.get("tags") or {}
    lat = element.get("lat") or (element.get("center") or {}).get("lat")
    lon = element.get("lon") or (element.get("center") or {}).get("lon")
    website = next((tags[k] for k in WEBSITE_TAGS if tags.get(k)), "")
    return {
        "name": tags.get("name", "").strip(),
        "kind": tags.get("tourism") or tags.get("amenity") or tags.get("shop") or tags.get("leisure") or "",
        "phone": (tags.get("phone") or tags.get("contact:phone") or tags.get("contact:mobile") or "").split(";")[0].strip(),
        "email": (tags.get("email") or tags.get("contact:email") or "").split(";")[0].strip(),
        "address": _address(tags),
        "stars": tags.get("stars", ""),
        "rooms": tags.get("rooms", ""),
        "lat": lat, "lon": lon,
        "website": website,
        "osm": f"https://www.openstreetmap.org/{element.get('type', 'node')}/{element.get('id', '')}",
    }


def find_places(what, area, without_website=False, limit=10):
    """Up to limit named places of a kind in an area. without_website keeps only those with no site on the map.

    Places with a phone or email come first: those are the ones someone can actually contact.
    """
    limit = max(1, min(int(limit or 10), 50))
    place = geocode(area)
    query = build_query(what, place, limit)
    text, last_error = None, None
    for url in OVERPASS_URLS:
        try:
            text = _get(url, data={"data": query}, timeout=90)
            break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
    if text is None:
        raise ScoutError(f"The map search didn't answer: {last_error}")
    elements = json.loads(text).get("elements", [])
    seen, places = set(), []
    for element in elements:
        found = place_from_element(element)
        key = found["name"].lower()
        if not found["name"] or key in seen:
            continue
        if without_website and found["website"]:
            continue
        seen.add(key)
        places.append(found)
    places.sort(key=lambda p: (not p["phone"] and not p["email"], not p["address"]))
    return places[:limit], place["name"]


class _TextExtractor:
    SKIP = re.compile(r"<(script|style|noscript|svg|head)\b.*?</\1>", re.IGNORECASE | re.DOTALL)

    @classmethod
    def text(cls, page):
        page = cls.SKIP.sub(" ", page)
        page = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", page, flags=re.IGNORECASE)
        page = re.sub(r"<[^>]+>", " ", page)
        page = html.unescape(page)
        lines = [" ".join(line.split()) for line in page.splitlines()]
        return "\n".join(line for line in lines if line)


def read_page(url, max_chars=MAX_PAGE_CHARS):
    """The readable text of a web page (no scripts or markup), cut to max_chars."""
    if not re.match(r"^https?://", str(url or ""), re.IGNORECASE):
        url = "https://" + str(url or "").lstrip("/")
    try:
        page = _get(url, accept="text/html,*/*", timeout=25)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise ScoutError(f"I couldn't open {url}: {exc}") from exc
    text = _TextExtractor.text(page)
    return text[:max_chars] + (" ...(cut)" if len(text) > max_chars else "")


def web_search(query, limit=6):
    """[{"title", "url", "snippet"}] from a plain web search (no API key)."""
    try:
        page = _get(SEARCH_URL, data={"q": query}, accept="text/html", timeout=25)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ScoutError(f"Web search failed: {exc}") from exc
    results = []
    anchor = re.compile(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
    snippet_pattern = re.compile(r'class="result__snippet"[^>]*>(.*?)</a>', re.DOTALL)
    matches = list(anchor.finditer(page))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(page)
        snippet = snippet_pattern.search(page, match.end(), end)
        url = html.unescape(match.group(1))
        target = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("uddg")
        if target:
            url = target[0]
        if url.startswith("//"):
            url = "https:" + url
        if "duckduckgo.com/y.js" in url:  # adverts
            continue
        results.append({"title": _TextExtractor.text(match.group(2)), "url": url,
                        "snippet": _TextExtractor.text(snippet.group(1)) if snippet else ""})
        if len(results) >= limit:
            break
    return results


SOCIAL_OR_LISTING = ("facebook.com", "instagram.com", "booking.com", "tripadvisor", "agoda.", "makemytrip",
                     "goibibo", "expedia", "justdial", "google.com", "hotels.com", "trivago", "yatra.com",
                     "oyorooms", "airbnb", "wikipedia", "openstreetmap", "youtube.com", "x.com", "twitter.com",
                     "linkedin.com", "indiamart", "sulekha", "zomato", "swiggy", "magicpin", "duckduckgo")


def find_own_website(name, area):
    """A website that looks like the business's own (not a booking or listing site), or ""."""
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if len(w) > 2 and w not in {"hotel", "the", "and"}]
    for result in web_search(f"{name} {area} official website", limit=8):
        host = urllib.parse.urlparse(result["url"]).netloc.lower()
        if not host or any(site in host for site in SOCIAL_OR_LISTING):
            continue
        squashed = host.replace("-", "").replace(".", "")
        if words and sum(w in squashed for w in words) >= max(1, min(2, len(words))):
            return result["url"]
    return ""
