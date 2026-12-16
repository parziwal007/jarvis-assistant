"""Long jobs: one big goal ("find every hotel in Goa without a website, build each one a site, and get
ready to call them") planned into steps and worked through by named helper agents in the background.

    Scout     finds places on the map, checks the web, reads pages, researches
    Dev       builds a website for each place (and publishes it once approved)
    Scribe    writes the emails, call scripts and the final report
    Operator  does ordinary laptop steps with Jarvis's normal tools

Each job lives in jarvis_jobs/<id>/ (job.json, the sites, call sheets, report) and is saved after every
item, so it carries on where it left off if Jarvis restarts.

Nothing reaches the outside world from a job on its own. Every email, call, publish or risky laptop
action becomes an item "awaiting your review": the user approves or rejects it (voice, typing or the HUD
panel). Approving opens a draft for the user to send, or, for publishing and AI calls, asks the user to
type CONFIRM first.
"""
import datetime
import html
import itertools
import json
import os
import re
import threading
import time
import webbrowser
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAX_STEPS = 8
MAX_RUNNING = 1
AGENTS = {
    "find_places": "Scout", "check_websites": "Scout", "research": "Scout", "read_page": "Scout",
    "build_sites": "Dev", "publish_sites": "Dev",
    "draft_emails": "Scribe", "call_scripts": "Scribe", "report": "Scribe",
    "laptop": "Operator",
}
PER_ITEM = {"check_websites", "build_sites", "publish_sites", "draft_emails", "call_scripts"}

_lock = threading.RLock()
_jobs = {}          # id -> job dict (the same shape as job.json)
_runners = {}       # id -> threading.Event (cancel) for jobs running in this session
_confirmations = {}  # review id -> ConfirmationRequest from a laptop step (kept in memory only)
_loaded = False
_notifier = None
_is_away = None
_held = []


class JobError(Exception):
    pass


# --------------------------------------------------------------------------- storage
def jobs_dir():
    return Path(os.getenv("JARVIS_JOBS_DIR", "").strip() or PROJECT_ROOT / "jarvis_jobs")


def max_items():
    try:
        return max(1, min(int(os.getenv("JARVIS_JOB_MAX_ITEMS", "10")), 50))
    except ValueError:
        return 10


def job_dir(job):
    return jobs_dir() / f"job-{job['id']:03d}"


def _save(job):
    folder = job_dir(job)
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / "job.json.tmp"
    with _lock:
        temp.write_text(json.dumps(job, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, folder / "job.json")


def _load_all():
    global _loaded
    with _lock:
        if _loaded:
            return
        _loaded = True
        root = jobs_dir()
        if not root.exists():
            return
        for path in sorted(root.glob("job-*/job.json")):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                _jobs[int(job["id"])] = job
            except (OSError, ValueError, KeyError, TypeError):
                continue


def _next_id():
    _load_all()
    with _lock:
        return max(_jobs, default=0) + 1


def _next_review_id():
    with _lock:
        ids = [r["id"] for job in _jobs.values() for r in job.get("reviews", [])]
        return max(ids, default=0) + 1


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _log(job, text):
    print(f"[Job {job['id']}] {text}")
    with _lock:
        job.setdefault("log", []).append({"at": _now(), "text": text})
        job["log"] = job["log"][-200:]


# --------------------------------------------------------------------------- notifications
def configure(notifier=None, is_away=None):
    """notifier(text) shows and speaks a message; is_away() says whether to hold it for later."""
    global _notifier, _is_away
    _notifier, _is_away = notifier, is_away


def _announce(text):
    away = False
    if _is_away is not None:
        try:
            away = bool(_is_away())
        except Exception:
            away = False
    if away or _notifier is None:
        with _lock:
            _held.append(text)
        return
    try:
        _notifier(text)
    except Exception:
        pass


def take_held():
    with _lock:
        lines, _held[:] = list(_held), []
    return " ".join(lines)


# --------------------------------------------------------------------------- planning
STEP_GUIDE = (
    "Step kinds (use only these; \"args\" as shown):\n"
    "- find_places {\"what\": kind of business, e.g. \"hotel\", \"area\": city or neighbourhood, "
    "\"without_website\": true/false, \"limit\": number}: Scout lists businesses from the map.\n"
    "- research {\"question\": ...}: Scout searches the web and writes notes.\n"
    "- read_page {\"url\": ...}: Scout reads one web page into the notes.\n"
    "- build_sites {\"offer\": guidance for the sites' style or content}: Dev builds a one-page website "
    "for every place found.\n"
    "- publish_sites {}: Dev asks the user to approve putting each site online.\n"
    "- draft_emails {\"offer\": what the email proposes}: Scribe writes an email to every place with an "
    "email address, for the user to review.\n"
    "- call_scripts {\"offer\": what the call proposes}: Scribe writes a short phone script for every place "
    "with a phone number, for the user to review and call.\n"
    "- laptop {\"request\": one ordinary instruction for Jarvis, e.g. \"open the Downloads folder\"}: "
    "Operator does it with the normal laptop tools.\n"
)


def _planner_prompt(user):
    return (
        "You plan long jobs for Jarvis, a desktop assistant, working for "
        f"{user}. Turn the goal into a short list of steps (at most {MAX_STEPS - 1}).\n"
        + STEP_GUIDE
        + "Respond with ONE JSON object: {\"title\": 3-6 word title, \"steps\": [{\"kind\": ..., \"args\": "
        "{...}, \"label\": short description}]}.\n"
        "Rules: contacting people is always drafting (draft_emails, call_scripts), never sending. \"Call them\" "
        "means call_scripts; \"email/mail them\" means draft_emails; \"show them the website\" means the "
        "emails and scripts mention the site, plus publish_sites. Only plan what the goal asks for. A final "
        "report is added automatically."
    )


def _fallback_plan(goal):
    """A plan without the language model, for the common "find places, build sites, contact them" shape."""
    text = goal.lower()
    match = re.search(r"(?:every|all|the)?\s*([a-z ]+?)s?\s+(?:in|near|around|at)\s+([a-z ,.'-]+?)"
                      r"(?:\s+(?:with|without|that|who|which|and|,)|$)", text)
    steps = []
    if match:
        steps.append({"kind": "find_places", "args": {
            "what": match.group(1).split()[-1], "area": match.group(2).strip(" ,."),
            "without_website": bool(re.search(r"without|no (?:web)?site|don'?t have", text)),
            "limit": max_items()}})
    if re.search(r"website|site|page", text) and re.search(r"build|make|create|design", text):
        steps.append({"kind": "build_sites", "args": {}})
    if re.search(r"\bmail|email", text):
        steps.append({"kind": "draft_emails", "args": {}})
    if re.search(r"\bcall|phone|ring", text):
        steps.append({"kind": "call_scripts", "args": {}})
    if not steps:
        steps.append({"kind": "laptop", "args": {"request": goal}})
    return {"title": goal[:40], "steps": steps}


def _parse_plan(content):
    match = re.search(r"\{.*\}", content or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list):
        return None
    return data


def normalise_steps(raw_steps):
    """Known kinds only, find_places before anything per-place, a website check after a "without website"
    search, and a report at the end."""
    steps = []
    for raw in raw_steps or []:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or raw.get("type") or "").strip()
        args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
        if kind not in AGENTS or kind in {"report", "check_websites"}:
            if isinstance(raw.get("request"), str):
                kind, args = "laptop", {"request": raw["request"]}
            else:
                continue
        if kind == "find_places":
            args["limit"] = max(1, min(int(float(args.get("limit") or max_items())), max_items()))
        steps.append({"kind": kind, "args": args, "label": str(raw.get("label") or "").strip()})
    if any(s["kind"] in PER_ITEM for s in steps) and not any(s["kind"] == "find_places" for s in steps):
        raise JobError("That job needs a list of places to work through. Tell me what to look for and where, "
                       "for example hotels in Goa.")
    finds = [s for s in steps if s["kind"] == "find_places"]
    others = [s for s in steps if s["kind"] != "find_places"]
    ordered = []
    for find in finds:
        ordered.append(find)
        if find["args"].get("without_website") in (True, "true", "True"):
            find["args"]["without_website"] = True
            ordered.append({"kind": "check_websites", "args": {}, "label": ""})
    ordered += others
    ordered = ordered[:MAX_STEPS - 1] + [{"kind": "report", "args": {}, "label": ""}]
    for index, step in enumerate(ordered, 1):
        step.update(id=index, agent=AGENTS[step["kind"]], status="waiting", note="", done=[])
        step["label"] = step["label"] or _default_label(step)
    return ordered


def _default_label(step):
    a = step["args"]
    return {
        "find_places": f"Find {a.get('what', 'places')}s in {a.get('area', 'the area')}"
                       + (" without a website" if a.get("without_website") else ""),
        "check_websites": "Double-check each place has no website",
        "research": f"Research: {a.get('question', '')}"[:70],
        "read_page": f"Read {a.get('url', 'the page')}"[:70],
        "build_sites": "Build a website for each place",
        "publish_sites": "Ask to publish each site",
        "draft_emails": "Draft an email to each place",
        "call_scripts": "Write a call script for each place",
        "laptop": str(a.get("request", "Laptop step"))[:70],
        "report": "Write the report",
    }[step["kind"]]


def plan(goal):
    """(title, steps) for a goal, from the language model or the built-in fallback."""
    from automation import tools
    from brain import llm

    data = None
    try:
        content, ok = llm.complete([{"role": "user", "content": f"Goal: {goal}"}],
                                   _planner_prompt(tools.user_name()), json_mode=True)
        data = _parse_plan(content) if ok else None
    except Exception as exc:
        print(f"[Jobs] Planner failed: {exc}")
    if data is None:
        data = _fallback_plan(goal)
    steps = normalise_steps(data.get("steps"))
    if len(steps) == 1:  # only the report: nothing to do
        steps = normalise_steps(_fallback_plan(goal)["steps"])
    title = " ".join(str(data.get("title") or goal).split())[:60]
    return title, steps


# --------------------------------------------------------------------------- starting and stopping
def start(goal):
    """Plans the goal and starts working on it in the background. Returns what to say."""
    goal = " ".join(str(goal or "").split())
    if not goal:
        raise JobError("Tell me what the job is.")
    _load_all()
    with _lock:
        if len(_runners) >= MAX_RUNNING:
            running = [_jobs[i]["title"] for i in _runners if i in _jobs]
            raise JobError(f"I'm already working on {', '.join(running) or 'a job'}. Ask me to cancel it, or wait.")
    title, steps = plan(goal)
    job = {"id": _next_id(), "goal": goal, "title": title, "status": "running", "created": _now(),
           "finished": None, "steps": steps, "items": [], "reviews": [], "notes": [], "log": [], "summary": ""}
    with _lock:
        _jobs[job["id"]] = job
    _save(job)
    _log(job, f"Planned: {' -> '.join(s['agent'] + ': ' + s['label'] for s in steps)}")
    _launch(job)
    plan_words = "; ".join(s["label"] for s in steps[:-1])
    return (f"Starting job {job['id']}, {title}. The plan: {plan_words}. I'll work on it in the background "
            "and put anything that contacts people in your review panel.")


def _launch(job):
    cancel = threading.Event()
    with _lock:
        _runners[job["id"]] = cancel
    threading.Thread(target=_run, args=(job, cancel), name=f"jarvis-job-{job['id']}", daemon=True).start()


def resume():
    """Carries on with jobs that were still running when Jarvis closed. Returns how many."""
    _load_all()
    count = 0
    with _lock:
        waiting = [job for job in _jobs.values() if job.get("status") == "running" and job["id"] not in _runners]
    for job in waiting[:MAX_RUNNING]:
        _log(job, "Resuming after a restart.")
        _launch(job)
        count += 1
    return count


def find(which=None):
    """The job a spoken reference means: a number, words from its title, or the latest one."""
    _load_all()
    with _lock:
        jobs = sorted(_jobs.values(), key=lambda j: j["id"])
    if not jobs:
        return None
    key = str(which or "").strip().lower()
    digits = "".join(ch for ch in key if ch.isdigit())
    if digits:
        return next((j for j in jobs if j["id"] == int(digits)), None)
    if key and key not in {"it", "that", "this", "the job", "latest", "last", "current"}:
        return next((j for j in reversed(jobs) if key in j["title"].lower() or key in j["goal"].lower()), None)
    running = [j for j in jobs if j["id"] in _runners]
    return (running or jobs)[-1]


def cancel(which=None):
    job = find(which)
    if job is None:
        return "There's no job to cancel."
    with _lock:
        event = _runners.get(job["id"])
    if event is None:
        return f"Job {job['id']} isn't running."
    event.set()
    return f"Stopping job {job['id']}, {job['title']}, after the current step."


# --------------------------------------------------------------------------- running
def _active_items(job):
    return [item for item in job["items"] if not item.get("skip")]


def _run(job, cancel_event):
    try:
        for step in job["steps"]:
            if step["status"] in ("done", "failed", "skipped"):
                continue
            if cancel_event.is_set():
                break
            step["status"] = "running"
            _save(job)
            _log(job, f"{step['agent']}: {step['label']}")
            try:
                note = HANDLERS[step["kind"]](job, step, cancel_event)
                step["status"], step["note"] = ("done", note or "")
            except Exception as exc:  # one failed step never kills Jarvis; later steps may still work
                step["status"], step["note"] = "failed", str(exc)
                _log(job, f"{step['agent']} failed: {exc}")
                if step["kind"] == "find_places":
                    break
            _save(job)
        with _lock:
            if cancel_event.is_set():
                job["status"] = "cancelled"
            elif any(s["status"] == "failed" for s in job["steps"]) and not job["items"] and not job["notes"]:
                job["status"] = "failed"
            else:
                job["status"] = "review" if _waiting_reviews(job) else "done"
            job["finished"] = _now()
        _save(job)
    finally:
        with _lock:
            _runners.pop(job["id"], None)
    if job["status"] != "cancelled":
        _announce(_finish_sentence(job))


def _finish_sentence(job):
    if job["status"] == "failed":
        failed = next((s for s in job["steps"] if s["status"] == "failed"), None)
        return f"Job {job['id']}, {job['title']}, couldn't finish: {failed['note'] if failed else 'it failed'}."
    waiting = len(_waiting_reviews(job))
    review = (f" {waiting} item{'s are' if waiting != 1 else ' is'} waiting for your review." if waiting else "")
    return f"Job {job['id']} is done: {job.get('summary') or job['title']}.{review}"


def _each_item(job, step, cancel_event, work):
    """Runs work(item) for every active item not yet done in this step, saving after each one."""
    count = 0
    for item in _active_items(job):
        if cancel_event.is_set():
            break
        if item["id"] in step["done"]:
            continue
        work(item)
        step["done"].append(item["id"])
        count += 1
        _save(job)
    return count


# --------------------------------------------------------------------------- Scout
def _find_places(job, step, cancel_event):
    from automation import scout

    args = step["args"]
    what = str(args.get("what") or "place")
    places, area_name = scout.find_places(what, str(args.get("area") or ""), bool(args.get("without_website")),
                                          int(args.get("limit") or max_items()))
    start = len(job["items"])
    for offset, place in enumerate(places, 1):
        place["id"] = start + offset
        job["items"].append(place)
    step["args"]["area_name"] = area_name
    short_area = area_name.split(",")[0]
    if not places:
        raise JobError(f"I didn't find any {what}s in {short_area}"
                       + (" without a website" if args.get("without_website") else "") + " on the map.")
    contactable = sum(1 for p in places if p["phone"] or p["email"])
    return f"Found {len(places)} {what}s in {short_area}, {contactable} with a phone or email."


def _check_websites(job, step, cancel_event):
    from automation import scout

    area = next((s["args"].get("area") for s in job["steps"] if s["kind"] == "find_places"), "")
    skipped = []

    def check(item):
        try:
            url = scout.find_own_website(item["name"], area)
        except scout.ScoutError:
            url = ""
        if url:
            item["skip"] = f"already has a website: {url}"
            item["website"] = url
            skipped.append(item["name"])

    _each_item(job, step, cancel_event, check)
    left = len(_active_items(job))
    return (f"{len(skipped)} turned out to have a website, so {left} remain." if skipped
            else f"None of the {left} seem to have a website.")


def _summarise(question, material):
    from brain import llm

    content, ok = llm.complete(
        [{"role": "user", "content": f"Question: {question}\n\nMaterial:\n{material[:12000]}"}],
        "Answer the question from the material in at most 6 short sentences of plain text. Say when the "
        "material doesn't answer it.", max_tokens=600)
    return content.strip() if ok else material[:600]


def _research(job, step, cancel_event):
    from automation import scout

    question = str(step["args"].get("question") or job["goal"])
    results = scout.web_search(question, limit=5)
    material = "\n".join(f"{r['title']} ({r['url']}): {r['snippet']}" for r in results)
    for result in results[:2]:
        if cancel_event.is_set():
            break
        try:
            material += f"\n\n[{result['url']}]\n" + scout.read_page(result["url"], 4000)
        except scout.ScoutError:
            continue
    note = _summarise(question, material)
    job["notes"].append({"question": question, "answer": note, "sources": [r["url"] for r in results[:5]]})
    return note[:200]


def _read_page(job, step, cancel_event):
    from automation import scout

    url = str(step["args"].get("url") or "")
    text = scout.read_page(url)
    note = _summarise(step["args"].get("question") or "Summarise this page.", text)
    job["notes"].append({"question": f"Read {url}", "answer": note, "sources": [url]})
    return note[:200]


# --------------------------------------------------------------------------- Dev
def _build_sites(job, step, cancel_event):
    from automation import sitebuilder, tools

    offer = str(step["args"].get("offer") or "")
    folder = job_dir(job) / "sites"

    def build(item):
        note = f"Sample website prepared for {item['name']} by {tools.user_name()}. Not live yet."
        item["site"] = str(sitebuilder.build_site(item, folder, offer, note))

    built = _each_item(job, step, cancel_event, build)
    _write_gallery(job)
    return f"Built {built} website{'s' if built != 1 else ''}."


def _publish_sites(job, step, cancel_event):
    added = []

    def ask(item):
        if item.get("site") and not item.get("site_url"):
            added.append(_add_review(job, "publish", item, f"Publish the website for {item['name']}",
                                     f"Put {item['name']}'s sample site online so they can open it from a link."))

    _each_item(job, step, cancel_event, ask)
    return f"{len(added)} site{'s' if len(added) != 1 else ''} waiting for your OK to publish."


# --------------------------------------------------------------------------- Scribe
def _site_mention(item):
    if item.get("site_url"):
        return item["site_url"]
    return "[website link]" if item.get("site") else ""


def _write(instruction, max_tokens=700):
    from brain import llm

    return llm.generate_text(instruction, max_tokens=max_tokens)


def _draft_emails(job, step, cancel_event):
    from automation import tools

    offer = str(step["args"].get("offer") or job["goal"])
    drafted, no_email = [], []

    def draft(item):
        if not item.get("email"):
            no_email.append(item["name"])
            return
        site = _site_mention(item)
        text = _write(
            f"Write a short, friendly first email from {tools.user_name()} to the owner of {item['name']}"
            f"{' (' + item['address'] + ')' if item.get('address') else ''}. Purpose: {offer}. "
            + (f"Mention that you already made them a free sample website they can look at: {site}. " if site else "")
            + "Under 130 words, honest, no pressure, no invented facts or prices, and end by asking if they'd "
            "like to talk. Put the subject on the first line as 'Subject: ...', then a blank line, then the body.")
        match = re.match(r"^\s*Subject:\s*(.+?)\s*\n+(.*)$", text, re.DOTALL | re.IGNORECASE)
        subject, body = (match.group(1).strip(), match.group(2).strip()) if match else (f"A website for {item['name']}", text)
        drafted.append(_add_review(job, "email", item, f"Email {item['name']}", body,
                                   {"to": item["email"], "subject": subject}))

    _each_item(job, step, cancel_event, draft)
    extra = f" {len(no_email)} have no email address on the map." if no_email else ""
    return f"Drafted {len(drafted)} email{'s' if len(drafted) != 1 else ''} for your review.{extra}"


def _call_scripts(job, step, cancel_event):
    from automation import tools

    offer = str(step["args"].get("offer") or job["goal"])
    written, no_phone = [], []

    def script(item):
        if not item.get("phone"):
            no_phone.append(item["name"])
            return
        site = _site_mention(item)
        text = _write(
            f"Write a short phone call script for {tools.user_name()} calling {item['name']}. Purpose: {offer}. "
            + (f"They made the business a free sample website and want to show it ({site}); offer to send the "
               "link on WhatsApp or email while on the call. " if site else "")
            + "Plain text with these parts on separate lines: Opening (who is calling and why, two sentences), "
            "Key points (three short lines), If they're interested, If they're busy or not interested. Honest, "
            "polite, under 160 words, no invented facts or prices.", max_tokens=600)
        review = _add_review(job, "call", item, f"Call {item['name']}", text, {"phone": item["phone"]})
        _write_call_sheet(job, item, review)
        written.append(review)

    _each_item(job, step, cancel_event, script)
    extra = f" {len(no_phone)} have no phone number on the map." if no_phone else ""
    return f"Wrote {len(written)} call script{'s' if len(written) != 1 else ''} for your review.{extra}"


def _laptop(job, step, cancel_event):
    from automation import app
    from brain import agent

    request = str(step["args"].get("request") or "")
    agent.set_cancel_event(cancel_event)
    outcome = agent.handle(request, "job", allow_background=False)
    if isinstance(outcome, app.ConfirmationRequest):
        review = _add_review(job, "action", None, request[:80], outcome.prompt.replace(
            "Type CONFIRM to proceed or CANCEL.", "").strip())
        with _lock:
            _confirmations[review["id"]] = outcome
        return "Needs your OK; it's in your review panel."
    return str(outcome or "Done.")[:300]


def _report(job, step, cancel_event):
    items = job["items"]
    active = _active_items(job)
    built = sum(1 for i in active if i.get("site"))
    parts = []
    if items:
        parts.append(f"{len(active)} of {len(items)} places worked on")
    if built:
        parts.append(f"{built} sites built")
    waiting = len(_waiting_reviews(job))
    if waiting:
        parts.append(f"{waiting} drafts to review")
    if job["notes"]:
        parts.append(f"{len(job['notes'])} research notes")
    job["summary"] = ", ".join(parts) or job["title"]
    _write_report(job)
    _write_gallery(job)
    return job["summary"]


HANDLERS = {
    "find_places": _find_places, "check_websites": _check_websites, "research": _research,
    "read_page": _read_page, "build_sites": _build_sites, "publish_sites": _publish_sites,
    "draft_emails": _draft_emails, "call_scripts": _call_scripts, "laptop": _laptop, "report": _report,
}


# --------------------------------------------------------------------------- files the user looks at
def _write_report(job):
    lines = [f"# Job {job['id']}: {job['title']}", "", f"Goal: {job['goal']}", f"Started: {job['created']}", ""]
    lines += ["## Steps", ""] + [f"- {s['agent']}: {s['label']} ({s['status']}) {s['note']}" for s in job["steps"]]
    if job["items"]:
        lines += ["", "## Places", ""]
        for item in job["items"]:
            contact = ", ".join(filter(None, [item.get("phone"), item.get("email"), item.get("address")]))
            state = item.get("skip") or ("site built" if item.get("site") else "")
            lines.append(f"- **{item['name']}**: {contact or 'no contact details'}. {state} {item.get('osm', '')}")
    for note in job["notes"]:
        lines += ["", f"## {note['question']}", "", note["answer"], ""] + [f"- {u}" for u in note["sources"]]
    if job["reviews"]:
        lines += ["", "## Awaiting your review", ""]
        lines += [f"- #{r['id']} {r['title']} ({r['status']})" for r in job["reviews"]]
    (job_dir(job) / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_gallery(job):
    """job folder/index.html: every place with its site, contact details and review state."""
    e = lambda v: html.escape(str(v or ""), quote=True)  # noqa: E731
    folder = job_dir(job)
    folder.mkdir(parents=True, exist_ok=True)
    cards = []
    for item in job["items"]:
        site = ""
        if item.get("site"):
            relative = Path(item["site"]).relative_to(folder).as_posix() if Path(item["site"]).is_relative_to(folder) else item["site"]
            site = f'<iframe src="{e(relative)}" loading="lazy"></iframe><a class="open" href="{e(relative)}" target="_blank">Open site</a>'
        reviews = " ".join(f'<span class="tag {e(r["status"])}">#{r["id"]} {e(r["kind"])} · {e(r["status"])}</span>'
                           for r in job["reviews"] if r.get("item") == item["id"])
        cards.append(
            f'<div class="card{" skip" if item.get("skip") else ""}"><h2>{e(item["name"])}</h2>'
            f'<p>{e(item.get("address"))}</p><p>{e(item.get("phone"))} {e(item.get("email"))}</p>'
            f'<p class="muted">{e(item.get("skip"))}</p>{site}<div>{reviews}</div></div>')
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Job {job['id']}: {e(job['title'])}</title>
<style>body{{font-family:Segoe UI,system-ui,sans-serif;background:#05090f;color:#d8f6ff;margin:0;padding:28px}}
h1{{font-weight:500;letter-spacing:.08em;color:#27d8ff}}.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:18px}}
.card{{border:1px solid #17445c;border-radius:12px;padding:16px;background:#08121c}}.card.skip{{opacity:.45}}
.card h2{{font-size:18px;margin:0 0 6px}}.card p{{margin:2px 0;font-size:13px}}.muted{{color:#6f93a3}}
iframe{{width:100%;height:240px;border:1px solid #17445c;border-radius:8px;margin-top:10px;background:#fff}}
.open{{color:#27d8ff;font-size:13px}}.tag{{display:inline-block;font-size:11px;padding:2px 8px;border-radius:99px;border:1px solid #27d8ff;margin:6px 4px 0 0}}
.tag.waiting{{border-color:#ffb238;color:#ffb238}}.tag.rejected{{opacity:.5}}</style></head>
<body><h1>JOB {job['id']:03d} // {e(job['title']).upper()}</h1><p class="muted">{e(job['goal'])}</p>
<div class="grid">{''.join(cards) or '<p>No places yet.</p>'}</div></body></html>"""
    (folder / "index.html").write_text(page, encoding="utf-8")


def _write_call_sheet(job, item, review):
    e = lambda v: html.escape(str(v or ""), quote=True)  # noqa: E731
    folder = job_dir(job) / "calls"
    folder.mkdir(parents=True, exist_ok=True)
    site = ""
    if item.get("site"):
        site = f'<p><a href="{e(Path(item["site"]).as_uri())}" target="_blank">Open their sample site</a></p>'
    tel = re.sub(r"[^\d+]", "", item.get("phone", ""))
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Call {e(item['name'])}</title>
<style>body{{font-family:Segoe UI,system-ui,sans-serif;max-width:720px;margin:40px auto;padding:0 20px;line-height:1.6}}
.num{{font-size:32px;font-weight:600}}pre{{white-space:pre-wrap;font-family:inherit;background:#f4f6f8;padding:18px;border-radius:10px}}</style>
</head><body><h1>Call {e(item['name'])}</h1><p class="num"><a href="tel:{e(tel)}">{e(item.get('phone'))}</a></p>
<p>{e(item.get('address'))}</p>{site}<h2>Script</h2><pre>{e(review['body'])}</pre></body></html>"""
    path = folder / f"call-{item['id']:02d}.html"
    path.write_text(page, encoding="utf-8")
    review["data"]["sheet"] = str(path)


# --------------------------------------------------------------------------- reviews
def _add_review(job, kind, item, title, body, data=None):
    with _lock:
        review = {"id": _next_review_id(), "job": job["id"], "kind": kind, "item": item["id"] if item else None,
                  "title": title, "body": body, "data": dict(data or {}), "status": "waiting", "note": ""}
        job["reviews"].append(review)
    return review


def _waiting_reviews(job):
    return [r for r in job.get("reviews", []) if r["status"] == "waiting"]


def _find_review(review_id):
    _load_all()
    try:
        review_id = int(str(review_id).strip().lstrip("#"))
    except ValueError:
        raise JobError("Which review? Say its number, like approve 3.")
    with _lock:
        for job in _jobs.values():
            for review in job.get("reviews", []):
                if review["id"] == review_id:
                    return job, review
    raise JobError(f"There's no review number {review_id}.")


def _item(job, review):
    return next((i for i in job["items"] if i["id"] == review.get("item")), {})


def _settle(job, review, status, note=""):
    with _lock:
        review["status"], review["note"] = status, note
        if job.get("status") == "review" and not _waiting_reviews(job):
            job["status"] = "done"
    _save(job)
    _write_gallery(job)


def approve(review_id):
    """Acts on an approved review. Returns what to say, or a ConfirmationRequest when it reaches outside."""
    from automation import outreach, tools

    job, review = _find_review(review_id)
    if review["status"] != "waiting":
        return f"Review {review['id']} is already {review['status']}."
    item = _item(job, review)
    kind = review["kind"]
    if kind == "email":
        body = review["body"].replace("[website link]", item.get("site_url") or "[website link]")
        said = tools.draft_email(to=review["data"]["to"], subject=review["data"].get("subject"), body=body)
        _settle(job, review, "approved", "draft opened")
        return f"Opened the email to {item.get('name', 'them')} as a draft. {said.split('.')[0]}."
    if kind == "call":
        if outreach.calling_configured():
            return tools.ask_to_confirm("job_call", f"call {item.get('name')}",
                                        f"Jarvis will phone {item.get('name')} at {review['data'].get('phone')} "
                                        "with your AI voice agent.", review_id=review["id"])
        sheet = review["data"].get("sheet")
        if sheet:
            webbrowser.open(Path(sheet).as_uri())
        _settle(job, review, "approved", "ready to dial")
        return (f"Opened the call sheet for {item.get('name')}: their number, the script and their sample site. "
                "Dial when you're ready.")
    if kind == "publish":
        if not outreach.publishing_configured():
            return ("Publishing needs a free Netlify account: add NETLIFY_AUTH_TOKEN to the .env file, then "
                    f"approve review {review['id']} again.")
        return tools.ask_to_confirm("job_publish", f"publish {item.get('name')}'s site",
                                    f"Jarvis will put the sample site for {item.get('name')} online on Netlify.",
                                    review_id=review["id"])
    if kind == "action":
        with _lock:
            request = _confirmations.pop(review["id"], None)
        if request is None:
            _settle(job, review, "rejected", "expired after a restart")
            return "That action expired when I restarted. Ask me to do it again."
        _settle(job, review, "approved")
        return request
    raise JobError(f"I don't know how to approve a {kind}.")


def run_confirmed(review_id):
    """After the typed CONFIRM: publish the site or place the call."""
    from automation import outreach

    job, review = _find_review(review_id)
    item = _item(job, review)
    try:
        if review["kind"] == "publish":
            url = outreach.publish_site(item["site"])
            with _lock:
                item["site_url"] = url
                for other in job["reviews"]:  # drafts not yet sent now carry the real link
                    if other.get("item") == item["id"] and other["status"] == "waiting":
                        other["body"] = other["body"].replace("[website link]", url)
            _settle(job, review, "approved", url)
            return f"{item['name']}'s site is live at {url}."
        if review["kind"] == "call":
            said = outreach.place_call(item["phone"], item["name"], item.get("site_url", ""), review["body"])
            _settle(job, review, "approved", "called")
            return said
    except outreach.OutreachError as exc:
        return str(exc)
    return "Nothing to do for that review."


def reject(review_id):
    job, review = _find_review(review_id)
    if review["status"] != "waiting":
        return f"Review {review['id']} is already {review['status']}."
    with _lock:
        _confirmations.pop(review["id"], None)
    _settle(job, review, "rejected")
    return f"Okay, dropped review {review['id']}, {review['title']}."


# --------------------------------------------------------------------------- telling the user
def status(which=None):
    job = find(which)
    if job is None:
        return "I haven't been given any jobs yet."
    current = next((s for s in job["steps"] if s["status"] == "running"), None)
    done = sum(1 for s in job["steps"] if s["status"] == "done")
    waiting = len(_waiting_reviews(job))
    if job["id"] in _runners and current:
        progress = ""
        if current["kind"] in PER_ITEM:
            progress = f", {len(current['done'])} of {len(_active_items(job))} places"
        text = (f"Job {job['id']}, {job['title']}: step {done + 1} of {len(job['steps'])}. "
                f"{current['agent']} is on {current['label'].lower()}{progress}.")
    else:
        text = f"Job {job['id']}, {job['title']}, is {job['status']}. {job.get('summary') or ''}".strip()
    if waiting:
        text += f" {waiting} item{'s' if waiting != 1 else ''} waiting for your review."
    return text


def list_reviews():
    _load_all()
    with _lock:
        waiting = [r for job in _jobs.values() for r in _waiting_reviews(job)]
    if not waiting:
        return "Nothing is waiting for your review."
    shown = "; ".join(f"{r['id']}: {r['title']}" for r in waiting[:8])
    more = f" and {len(waiting) - 8} more" if len(waiting) > 8 else ""
    return (f"{len(waiting)} waiting for your review: {shown}{more}. Say approve or reject with the number, "
            "or use the review panel.")


def show(which=None):
    """Opens the job's gallery page (every place and its site) in the browser."""
    job = find(which)
    if job is None:
        return "I haven't been given any jobs yet."
    _write_gallery(job)
    webbrowser.open((job_dir(job) / "index.html").as_uri())
    return f"Opened job {job['id']}'s results."


def snapshot():
    """For the HUD: recent jobs with their steps."""
    _load_all()
    with _lock:
        jobs = sorted(_jobs.values(), key=lambda j: j["id"])[-4:]
        return [{
            "id": j["id"], "title": j["title"], "status": j["status"], "running": j["id"] in _runners,
            "steps": [{"agent": s["agent"], "label": s["label"], "status": s["status"],
                       "progress": (f"{len(s['done'])}/{len(_active_items(j))}" if s["kind"] in PER_ITEM
                                    and s["status"] == "running" else "")} for s in j["steps"]],
        } for j in reversed(jobs) if j["status"] in ("running", "review") or j["id"] in _runners
            or (j.get("finished") and time.time() - _stamp(j["finished"]) < 600)]


def _stamp(text):
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return 0


def reviews_snapshot():
    """For the HUD's "Awaiting your review" panel."""
    _load_all()
    with _lock:
        waiting = [r for job in _jobs.values() for r in _waiting_reviews(job)]
    return [{"id": r["id"], "job": r["job"], "kind": r["kind"], "title": r["title"], "body": r["body"][:600],
             "to": r["data"].get("to") or r["data"].get("phone") or ""} for r in waiting[:20]]


QUICK = re.compile(r"^(?:jarvis\W+)?(approve|accept|okay|ok|reject|decline|drop|skip)\s+(?:review\s*)?(?:number\s*|#\s*)?(\d+)\W*$",
                   re.IGNORECASE)


def quick_command(text):
    """"approve 3" / "reject review 3" without asking the language model (the HUD buttons send these)."""
    match = QUICK.match(str(text or "").strip())
    if not match:
        return None
    try:
        if match.group(1).lower() in {"approve", "accept", "okay", "ok"}:
            return approve(match.group(2))
        return reject(match.group(2))
    except JobError as exc:
        return str(exc)


def reset():
    """For tests."""
    global _loaded
    with _lock:
        for event in _runners.values():
            event.set()
        _runners.clear()
        _jobs.clear()
        _confirmations.clear()
        _held.clear()
        _loaded = False
