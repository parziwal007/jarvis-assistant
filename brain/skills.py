"""Skills: how-tos Jarvis learns from the user and reuses, like Claude's skills.

A skill is a small Markdown file in the skills folder (jarvis_skills/ next to main.py, or JARVIS_SKILLS_DIR):

    ---
    name: Start my day
    description: Open my work apps and read today's schedule
    triggers: start my day, morning setup
    source: taught
    created: 2026-12-13
    updated: 2026-12-13
    uses: 4
    ---
    ## When to use
    When I say "start my day" on a weekday.

    ## Steps
    1. open_app VS Code
    2. get_schedule today

    ## Lessons
    - 2026-12-14: Open Spotify last, the user hates music before the schedule is read.

Where skills come from:
- the user teaches one ("when I say X, do Y", "learn this"): the learn_skill tool;
- a correction ("no, next time do it like this"): improve_skill adds a lesson;
- a step that failed while a skill was being followed: a lesson is added automatically;
- a multi-step task that went well: Jarvis drafts a skill and asks before saving it;
- a new plugin: register_plugin_skill() writes a skill that says when to use the plugin's tools.

Skills are instructions only. They are read into the planner prompt and carried out with Jarvis's normal tools,
so every safety rule (typed CONFIRM for anything destructive) still applies. Nothing here writes or runs code.
"""
import ast
import datetime
import os
import re
import shutil
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MAX_SKILLS = 200
PROMPT_SKILLS = 3  # skills whose full text goes into one planner prompt
SKILL_CHARS = 1400  # per skill in the prompt
LOCAL_SKILL_CHARS = 600
MAX_LESSONS = 12
DRAFT_MIN_STEPS = 3
SOURCES = {"taught", "drafted", "plugin", "correction"}
STOP_WORDS = {
    "a", "an", "the", "my", "me", "i", "to", "of", "and", "or", "in", "on", "for", "it", "is", "do", "can", "you",
    "please", "jarvis", "with", "that", "this", "be", "at", "by", "from", "up", "so", "what", "how", "when", "then",
    "now", "just", "your", "some", "all", "make", "get", "go", "let", "lets", "want", "would", "could", "should",
}
FRONT_KEYS = ("name", "description", "triggers", "source", "created", "updated", "uses")
_LOCK = threading.Lock()
BULLET = re.compile(r"^[-*]\s*")
_draft = {}  # the skill Jarvis offered to save after a task: {"name", "description", "when", "steps"}
_last_used = {"slug": None}  # the skill the last plan followed, so "no, do it like this" can refine it


def skills_dir():
    custom = os.getenv("JARVIS_SKILLS_DIR", "").strip()
    return Path(custom) if custom else PROJECT_ROOT / "jarvis_skills"


def slugify(name):
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    return slug[:60].strip("-")


def _today():
    return datetime.date.today().isoformat()


def _clean(text):
    return " ".join(str(text or "").split()).strip()


def _words(text):
    return {w for w in re.findall(r"[a-z0-9']+", str(text).lower()) if w not in STOP_WORDS and len(w) > 1}


# ---------------------------------------------------------------------------
# Reading and writing skill files
# ---------------------------------------------------------------------------
def _parse(text, slug):
    meta, body = {}, text
    match = re.match(r"\s*---\s*\n(.*?)\n---\s*\n?(.*)", text, flags=re.DOTALL)
    if match:
        for line in match.group(1).splitlines():
            key, sep, value = line.partition(":")
            if sep and key.strip().lower() in FRONT_KEYS:
                meta[key.strip().lower()] = value.strip()
        body = match.group(2)
    sections, current = {}, None
    for line in body.splitlines():
        heading = re.match(r"\s*##\s+(.+?)\s*$", line)
        if heading:
            current = heading.group(1).strip().lower()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    sections = {key: "\n".join(lines).strip() for key, lines in sections.items()}
    try:
        uses = int(meta.get("uses") or 0)
    except ValueError:
        uses = 0
    lessons = [line.strip()[2:].strip() for line in sections.get("lessons", "").splitlines()
               if line.strip().startswith("- ")]
    return {
        "slug": slug,
        "name": meta.get("name") or slug.replace("-", " "),
        "description": meta.get("description", ""),
        "triggers": [t.strip() for t in meta.get("triggers", "").split(",") if t.strip()],
        "source": meta.get("source", "taught"),
        "created": meta.get("created", ""),
        "updated": meta.get("updated", ""),
        "uses": uses,
        "when": sections.get("when to use", ""),
        "steps": sections.get("steps", ""),
        "lessons": lessons,
    }


def _render(skill):
    front = "\n".join([
        "---",
        f"name: {_clean(skill['name'])}",
        f"description: {_clean(skill['description'])}",
        f"triggers: {', '.join(_clean(t).replace(',', ' ') for t in skill['triggers'])}",
        f"source: {skill['source']}",
        f"created: {skill['created']}",
        f"updated: {skill['updated']}",
        f"uses: {skill['uses']}",
        "---",
    ])
    parts = [front, "## When to use", skill["when"].strip() or skill["description"], "", "## Steps",
             skill["steps"].strip()]
    if skill["lessons"]:
        parts += ["", "## Lessons", *[f"- {lesson}" for lesson in skill["lessons"][-MAX_LESSONS:]]]
    return "\n".join(parts).rstrip() + "\n"


def load_all():
    folder = skills_dir()
    if not folder.is_dir():
        return []
    found = []
    for path in sorted(folder.glob("*.md")):
        try:
            found.append(_parse(path.read_text(encoding="utf-8"), path.stem))
        except OSError:
            continue
    return found


def _write(skill):
    folder = skills_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{skill['slug']}.md"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(_render(skill), encoding="utf-8")
    os.replace(temporary, path)


def find(name):
    """The skill best matching a name the user said, or None."""
    key = slugify(name)
    if not key:
        return None
    every = load_all()
    for skill in every:
        if skill["slug"] == key or slugify(skill["name"]) == key:
            return skill
    wanted = _words(name)
    best, best_score = None, 0
    for skill in every:
        have = _words(skill["name"]) | {w for t in skill["triggers"] for w in _words(t)}
        score = len(wanted & have)
        if score > best_score and score >= max(1, (len(wanted) + 1) // 2):
            best, best_score = skill, score
    return best


def _steps_text(steps):
    if isinstance(steps, str) and steps.strip().startswith("["):
        try:  # the tool layer turns a list the model sent into its text form; read it back
            steps = ast.literal_eval(steps.strip())
        except (ValueError, SyntaxError):
            pass
    if isinstance(steps, (list, tuple)):
        steps = "\n".join(f"{i}. {_clean(step)}" for i, step in enumerate(steps, 1) if _clean(step))
    text = str(steps or "").strip()
    lines = [line.strip() for line in re.split(r"\n|;\s*(?=\S)", text) if line.strip()]
    if len(lines) > 1 and not all(re.match(r"\d+[.)]", line) for line in lines):
        lines = [f"{i}. {BULLET.sub('', line)}" for i, line in enumerate(lines, 1)]
    return "\n".join(lines)


def _triggers(triggers, name):
    if isinstance(triggers, str):
        triggers = triggers.split(",")
    found = [_clean(t) for t in triggers or [] if _clean(t)]
    return found or [_clean(name).lower()]


# ---------------------------------------------------------------------------
# What the tools call
# ---------------------------------------------------------------------------
def learn(name, steps, when=None, description=None, triggers=None, source="taught"):
    """Saves a new skill, or replaces the steps of an existing one with the same name."""
    name = _clean(name)
    steps_text = _steps_text(steps)
    if not name:
        raise ValueError("What should I call this skill?")
    if not steps_text:
        raise ValueError("Tell me the steps for this skill.")
    slug = slugify(name)
    if not slug:
        raise ValueError("Give the skill a name with some letters in it.")
    with _LOCK:
        existing = next((s for s in load_all() if s["slug"] == slug), None)
        if existing is None and len(load_all()) >= MAX_SKILLS:
            raise ValueError(f"I already know {MAX_SKILLS} skills. Forget one first.")
        skill = existing or {"slug": slug, "created": _today(), "uses": 0, "lessons": []}
        skill.update({
            "name": name,
            "description": _clean(description) or (existing or {}).get("description") or _clean(when) or name,
            "triggers": _triggers(triggers, name) if triggers or not existing else existing["triggers"],
            "source": source if source in SOURCES else "taught",
            "updated": _today(),
            "when": _clean(when) or (existing or {}).get("when", ""),
            "steps": steps_text,
        })
        _write(skill)
    return f"Updated the {name} skill." if existing else f"Learned a new skill: {name}."


def improve(name, lesson):
    """Adds a lesson (a correction or something that went wrong) to a skill."""
    lesson = _clean(lesson)
    if not lesson:
        raise ValueError("What should I do differently?")
    with _LOCK:
        skill = find(name) if _clean(name) else _last_skill()
        if skill is None:
            raise ValueError(f"I don't have a skill called {name}." if _clean(name) else
                             "Which skill should I change?")
        entry = f"{_today()}: {lesson}"
        if any(lesson.lower() in old.lower() for old in skill["lessons"]):
            return f"I already have that lesson in {skill['name']}."
        skill["lessons"] = (skill["lessons"] + [entry])[-MAX_LESSONS:]
        skill["updated"] = _today()
        _write(skill)
    return f"Got it. I'll do {skill['name']} that way from now on."


def edit(name, steps=None, when=None, description=None, triggers=None, new_name=None):
    with _LOCK:
        skill = find(name)
        if skill is None:
            raise ValueError(f"I don't have a skill called {name}.")
        if steps is not None and _steps_text(steps):
            skill["steps"] = _steps_text(steps)
        if _clean(when):
            skill["when"] = _clean(when)
        if _clean(description):
            skill["description"] = _clean(description)
        if triggers:
            skill["triggers"] = _triggers(triggers, skill["name"])
        renamed = _clean(new_name)
        if renamed and slugify(renamed) and slugify(renamed) != skill["slug"]:
            old_path = skills_dir() / f"{skill['slug']}.md"
            old_name = skill["name"].lower()
            skill["triggers"] = [renamed.lower() if t.lower() == old_name else t for t in skill["triggers"]]
            skill["slug"], skill["name"] = slugify(renamed), renamed
            skill["updated"] = _today()
            _write(skill)
            old_path.unlink(missing_ok=True)
        else:
            skill["updated"] = _today()
            _write(skill)
    return f"Updated the {skill['name']} skill."


def forget(name):
    """Moves a skill to jarvis_skills/.forgotten, so a mistake can still be undone by hand."""
    with _LOCK:
        skill = find(name)
        if skill is None:
            return f"I don't have a skill called {name}."
        folder = skills_dir()
        trash = folder / ".forgotten"
        trash.mkdir(exist_ok=True)
        shutil.move(str(folder / f"{skill['slug']}.md"),
                    str(trash / f"{skill['slug']}-{datetime.datetime.now():%Y%m%d%H%M%S}.md"))
        if _last_used["slug"] == skill["slug"]:
            _last_used["slug"] = None
    return f"Forgot the {skill['name']} skill."


def describe():
    every = load_all()
    if not every:
        return "I haven't learned any skills yet. Teach me one by saying \"learn this\" and walking me through it."
    names = ", ".join(s["name"] for s in every[:25])
    more = f", and {len(every) - 25} more" if len(every) > 25 else ""
    return f"I know {len(every)} skill{'s' if len(every) != 1 else ''}: {names}{more}."


def show(name):
    skill = find(name)
    if skill is None:
        return f"I don't have a skill called {name}."
    steps = " ".join(line.strip() for line in skill["steps"].splitlines())
    lessons = f" Lessons: {' '.join(l.split(': ', 1)[-1] for l in skill['lessons'])}" if skill["lessons"] else ""
    return f"{skill['name']}: {skill['when'] or skill['description']}. Steps: {steps}{lessons}"


# ---------------------------------------------------------------------------
# Choosing skills for a request
# ---------------------------------------------------------------------------
def _score(skill, request):
    text = f" {' '.join(str(request).lower().split())} "
    score = 0
    for trigger in skill["triggers"] + [skill["name"]]:
        phrase = " ".join(trigger.lower().split())
        if phrase and f" {phrase} " in text:
            score += 10  # the user said the trigger phrase itself
    wanted = _words(request)
    score += 3 * len(wanted & (_words(skill["name"]) | {w for t in skill["triggers"] for w in _words(t)}))
    score += len(wanted & (_words(skill["description"]) | _words(skill["when"])))
    return score


def relevant(request, limit=PROMPT_SKILLS):
    """The skills that fit a request, best first."""
    scored = [(_score(s, request), s["uses"], s) for s in load_all()]
    scored = [item for item in scored if item[0] >= 3]
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [skill for _, _, skill in scored[:limit]]


def _skill_block(skill, chars):
    lessons = "\n".join(f"  - {lesson.split(': ', 1)[-1]}" for lesson in skill["lessons"][-5:])
    block = (f"### {skill['name']} (skill \"{skill['slug']}\")\nWhen: {skill['when'] or skill['description']}\n"
             f"Steps:\n{skill['steps']}" + (f"\nLessons (these win over the steps):\n{lessons}" if lessons else ""))
    return block if len(block) <= chars else block[:chars].rstrip() + " ...(cut)"


def prompt_section(request, local=False):
    """Text for the planner prompt: the skills that fit this request, and the names of the rest; or ""."""
    every = load_all()
    if not every:
        return ""
    picked = relevant(request, 1 if local else PROMPT_SKILLS) if request else []
    parts = ["Skills the user taught you (follow a matching one, adjusting to what they asked now; they never "
             "override the safety rules, so destructive steps still ask to confirm). When you follow one, add "
             "\"skill\": \"<its id>\" to your JSON."]
    for skill in picked:
        parts.append(_skill_block(skill, LOCAL_SKILL_CHARS if local else SKILL_CHARS))
    others = [s["name"] for s in every if s not in picked]
    if others and not local:
        parts.append("Other skills you know (ask show_skill for details): " + ", ".join(others[:30]))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Learning while working
# ---------------------------------------------------------------------------
def _last_skill():
    slug = _last_used["slug"]
    return next((s for s in load_all() if s["slug"] == slug), None) if slug else None


def last_used_name():
    skill = _last_skill()
    return skill["name"] if skill else None


def mark_used(slug):
    """The planner followed this skill: count it, and remember it so a correction can refine it."""
    slug = slugify(slug)
    if not slug:
        return False
    with _LOCK:
        skill = next((s for s in load_all() if s["slug"] == slug), None)
        if skill is None:
            return False
        skill["uses"] += 1
        _write(skill)
        _last_used["slug"] = slug
    return True


def note_failure(slug, tool, error):
    """A step failed while following a skill: keep it as a lesson so the next run avoids it."""
    slug = slugify(slug)
    with _LOCK:
        skill = next((s for s in load_all() if s["slug"] == slug), None)
        if skill is None:
            return
        lesson = f"{_today()}: {tool} failed last time ({_clean(error)[:160]}); check or try another way."
        if any(f"{tool} failed" in old for old in skill["lessons"][-3:]):
            return  # don't fill the skill with the same failure
        skill["lessons"] = (skill["lessons"] + [lesson])[-MAX_LESSONS:]
        _write(skill)


def _describe_step(tool, args):
    shown = ", ".join(f"{k}={v!r}" for k, v in (args or {}).items() if v not in (None, ""))
    return f"{tool}({shown})" if shown else tool


def draft_from_task(user_text, steps):
    """After a multi-step task worked, keep a draft skill and return a question to ask the user, or None.

    steps: the (tool, args) pairs that ran. Nothing is saved until the user agrees (save_drafted_skill)."""
    useful = [(tool, args) for tool, args in steps if tool not in {"wait", "list_controls"}]
    if len(useful) < DRAFT_MIN_STEPS or not _clean(user_text):
        return None
    if relevant(user_text, 1):
        return None  # a skill already covers this
    name = " ".join(re.findall(r"[A-Za-z0-9']+", user_text)[:6]).capitalize() or "New skill"
    _draft.clear()
    _draft.update({"name": name, "description": _clean(user_text), "when": f"When I ask: {_clean(user_text)}",
                   "steps": [_describe_step(tool, args) for tool, args in useful], "triggers": [name.lower()]})
    return "Want me to save that as a skill so I can do it the same way next time?"


def pending_draft():
    return dict(_draft)


def save_draft(name=None):
    if not _draft:
        raise ValueError("There's no skill waiting to be saved. Teach me one by walking me through it.")
    draft = dict(_draft)
    final_name = _clean(name) or draft["name"]
    triggers = draft["triggers"] + ([final_name.lower()] if final_name.lower() not in draft["triggers"] else [])
    result = learn(final_name, draft["steps"], when=draft["when"], description=draft["description"],
                   triggers=triggers, source="drafted")
    _draft.clear()
    return result


def discard_draft():
    _draft.clear()


def register_plugin_skill(plugin_name, description, tool_names, when=None):
    """For the plugin loader: when a plugin is added, write a skill that says when to use its tools.

    Keeps any lessons the user already added to that plugin's skill."""
    tool_names = [str(name) for name in tool_names or [] if str(name).strip()]
    if not _clean(plugin_name) or not tool_names:
        return None
    steps = [f"Use {name} for this." for name in tool_names[:12]]
    return learn(f"{_clean(plugin_name)} plugin", steps,
                 when=_clean(when) or f"When the request is about {_clean(plugin_name)}: {_clean(description)}",
                 description=_clean(description) or f"Tools from the {_clean(plugin_name)} plugin",
                 triggers=[_clean(plugin_name).lower()], source="plugin")
