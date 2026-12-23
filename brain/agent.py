"""Turns a spoken or typed request into a plan of laptop actions and runs it.

One language-model call returns JSON like:
    {"actions": [{"tool": "open_app", "args": {"name": "spotify"}}], "reply": "..."}
The actions run in order through automation.tools.execute(). Questions and chat
come back with no actions, and "reply" is the answer.
"""
import datetime
import hashlib
import json
import threading
import logging
import re

from automation import app, tools
from brain import answer_cache, llm, local_model, memory, offline, persona, profile, router, skills, tasks

MAX_ACTIONS = 6
MAX_ROUNDS = 4  # plan -> act -> look at the results -> plan again, at most this many times
MAX_TOTAL_STEPS = 12
RESULT_CHARS = 1500  # how much of one tool's output the planner sees again
logger = logging.getLogger(__name__)


LOCAL_RULES = (
    "Rules:\n"
    "- Information or conversation only: \"actions\": [] and the answer in \"reply\" (short spoken English, "
    "no markdown).\n"
    "- Laptop tasks: list the tool calls in order (at most {max_actions}) and set \"reply\" to one short line "
    "about what you're doing. Never claim something already happened.\n"
    "- Set \"done\": false only when you must see the results before the next step; you then get a "
    "[Tool results] message and either continue or finish with no actions and a one-sentence summary.\n"
    "- Long writing: pass an instruction in \"write_about\"; never write it yourself.\n"
    "- \"Open X folder\" means open_folder; \"delete X\" means delete_item (it asks to confirm); \"close X\" "
    "means close_app; \"click X\" means click_on; \"type X\" means type_text.\n"
    "- run_powershell only when no tool fits; answer from its output in plain words.\n"
    "- \"Remember that X\" means remember; also remember lasting facts the user mentions (never secrets).\n"
    "- The internet is down: web, YouTube, email, WhatsApp, calendar and code review can't be used. If the "
    "user needs one of those, say so in \"reply\" with no actions.\n"
    "- Use only the listed tools and argument names, fill every required argument, and never do anything "
    "the user did not ask for. If the request is unclear, ask one short question with no actions.\n"
)


def _skills_section(request, local=False):
    """The learned skills that fit this request (and a pending skill offer), for the planner prompt."""
    try:
        section = skills.prompt_section(request, local=local)
        draft = skills.pending_draft()
    except Exception as exc:  # a broken skill file must never stop Jarvis from planning
        logger.warning("Couldn't read skills: %s", exc)
        return ""
    if draft:
        section += ("\n" if section else "") + (
            f"You just offered to save the last task as a skill called \"{draft['name']}\". If the user agrees, "
            "call save_drafted_skill (pass a name only if they gave one). If they decline or move on, ignore it.")
    return f"{section}\n\n" if section else ""


SKILL_RULES = (
    "- Skills: \"when I say X, do Y\", \"learn this\", \"here's how to do X\" or \"always do X like this\" "
    "mean learn_skill (name it, and write clear numbered steps using tool names where they fit). When the user "
    "corrects how you did something (\"no, next time...\", \"you should have...\"), do what they asked and also "
    "call improve_skill, without a name if you just followed a skill, otherwise learn_skill. \"What skills do you "
    "have\" means list_skills; \"forget the X skill\" means forget_skill. Skills are instructions only: never "
    "write or change program code because of one.\n"
)


def _right_now(user_text=None, local=False):
    """The part of a prompt that changes from request to request: how they like to be talked to at this hour,
    the clock, and the skills and memories that match this request. It goes LAST, after the long fixed part (personality,
    tools, rules), so that fixed part stays byte-for-byte the same and the provider's or Ollama's prompt cache
    can reuse it instead of reading thousands of tokens again."""
    remembered = memory.prompt_section(user_text)
    taught = _skills_section(user_text or "", local=local).strip()
    return (
        "\n\n[Right now]\n"
        f"{persona.personal(user_text)}\n"
        f"Current local date and time: {datetime.datetime.now():%A %d %B %Y, %I:%M %p}."
        + (f"\n\n{remembered}" if remembered else "")
        + (f"\n\n{taught}" if taught else "")
    )


def _local_planner_prompt(spoken=False, user_text=None):
    """A shorter prompt for the local model: fewer tools and rules, so it's fast on a laptop."""
    return _local_planner_static(spoken) + _right_now(user_text, local=True)


def _local_planner_static(spoken=False):
    example = json.dumps({"actions": [{"tool": "set_volume", "args": {"level": 30}}],
                          "reply": "Setting the volume to 30.", "done": True})
    return (
        f"{persona.core()}\n"
        "The internet is down right now, so you are running on a local model.\n"
        f"Tools:\n{tools.describe_tools(tools.offline_tool_names())}\n\n"
        "Respond with ONE JSON object and nothing else, in this shape:\n"
        f"{example}\n\n"
        + LOCAL_RULES.format(max_actions=MAX_ACTIONS)
        + SKILL_RULES
        + ("- This was heard by the microphone. If it clearly isn't meant for Jarvis, return "
           "{\"actions\": [], \"reply\": \"\"}.\n" if spoken else "")
    )


def _planner_prompt(spoken=False, user_text=None):
    return _planner_static(spoken) + _right_now(user_text)


def _planner_static(spoken=False):
    """Everything in the planner prompt that doesn't change between requests (see _right_now)."""
    example = json.dumps({
        "actions": [
            {"tool": "write_in_notepad", "args": {"write_about": "a 300-word essay about the sun", "title": "Sun essay"}},
        ],
        "reply": "Writing your essay on the sun in Notepad.",
        "done": True,
    })
    return (
        f"{persona.core()}\n"
        "You can operate the laptop with these tools:\n"
        f"{tools.describe_tools()}\n\n"
        "Respond with ONE JSON object and nothing else, in this shape:\n"
        f"{example}\n\n"
        "Rules:\n"
        "- If the user wants information or conversation only, return \"actions\": [] and put the answer in "
        "\"reply\": concise, natural spoken English, no markdown, no lists of symbols.\n"
        f"- If the user wants something done on the laptop, list the tool calls in order (at most {MAX_ACTIONS}). "
        "Then \"reply\" is one short line about what you're doing. The app reports the real results, so never "
        "claim something already happened.\n"
        "- Multi-step work: set \"done\": true when these actions finish the request, which is the usual case. "
        "Set \"done\": false only when you must see these actions' results before choosing the next step (for "
        "example check_email before replying to the urgent ones, or find files before opening the right one). "
        "You will then get a [Tool results] message: either return the next actions, or, when the request is "
        "finished, return no actions and a short spoken summary in \"reply\" (one or two sentences: what was "
        "done, what failed, and anything the user still has to decide). If a step failed, try another way once "
        "or explain the problem; never repeat the same failing call.\n"
        "- Background work: set \"background\": true (and a 3-6 word \"task_title\") when the request will "
        "take a while and needs nothing on screen from the user meanwhile: long writing, code reviews, "
        "researching and summarizing, going through mail, or when the user says \"in the background\" or "
        "\"meanwhile\". Jarvis then keeps listening and reports when it finishes, so \"reply\" says what you "
        "started. Quick actions, anything needing confirmation and media controls are never background. "
        "\"What are you working on\" means list_tasks; \"stop/cancel that task\" means cancel_task.\n"
        "- Big jobs: a goal with several stages or many targets (\"find every X in Y and build/email/call "
        "them\", \"research A then make B\") means ONE start_job call with the whole goal in the user's words; "
        "never plan those stages yourself. \"How's the job going\" means job_status; \"show me the results\" "
        "means show_job; \"what's waiting for me\" means list_reviews; \"approve/reject 3\" means "
        "approve_review/reject_review.\n"
        "- For essays, letters, email bodies or any long writing, do NOT write the text yourself. Pass a clear "
        "instruction in \"write_about\" (or \"about\" for email) and the tool will write it.\n"
        "- \"Open Notepad and write X\" means write_in_notepad. \"Type X\" means type_text into the current window. "
        "\"Lower the voice/sound\" means set_volume. \"Play X\" or \"play X's latest video\" means youtube_play "
        "(it opens and starts the video). youtube_search only lists results. media_control only pauses, resumes "
        "or skips something already playing.\n"
        "- For email, pass the recipient's email if the user said it, otherwise their name exactly as said. "
        "Never invent an email address.\n"
        "- \"Message/WhatsApp/text X ...\" or \"write hi to X\" means whatsapp_message (one call per person). Put "
        "dictated words in \"text\" (\"write hi to Adi\" -> text \"hi\"; \"write high\" is a mishearing of "
        "\"write hi\"); use \"about\" only when Jarvis should "
        "compose it. If the user gave no content, ask what to say. Use whatsapp_send only when the user says "
        "\"send it\" (or similar) after a message is ready.\n"
        "- Private, incognito or InPrivate browsing means private_browse.\n"
        "- Spotify requests (\"play my liked songs\", \"play X on Spotify\") mean spotify_play, not youtube_play or "
        "open_app. Only use youtube_play when the user says YouTube or doesn't mention Spotify.\n"
        "- \"Read what you wrote\", \"read the essay/note in Notepad\" mean read_last_written. If the user asks to "
        "write something and read it out, set read_aloud true on write_in_notepad.\n"
        "- \"Open X folder\" or \"open X\" where X isn't an app means open_folder with X exactly as said "
        "(\"open solo leveling folder\" -> name \"solo leveling\"). Never replace it with \"project\".\n"
        "- \"Create/make a folder\" means create_folder. If the user gave the name in an earlier message "
        "(\"name it capstone\"), use it; never call open_folder for a folder that is being created.\n"
        "- \"Open the X folder in/through/with VS Code (or Visual Studio)\" means open_folder with app \"vs code\"; "
        "never just open VS Code on its own. \"Open that folder in VS Code\" uses name \"that folder\".\n"
        "- \"Look at / read / check / explain / review the code\", \"find bugs\", \"what does this project or "
        "file do\" mean review_code (pass the user's question; folder only if they named one, else it uses the "
        "folder just opened).\n"
        "- Files and folders: \"delete X\" means delete_item (it asks for confirmation; never call confirm_delete "
        "in the same plan). \"Yes, delete it\" right after Jarvis asked means confirm_delete. \"Save/move/put X in "
        "the Y folder\" means save_to_folder (copy true if they said copy). \"Write an essay ... and save it in "
        "the Y folder\" means write_in_notepad with folder Y. \"That folder\" means the folder Jarvis just opened "
        "or created.\n"
        "- Recording: \"record a video of me\", \"record from my camera\", or \"start recording\" right after the "
        "Camera app was opened mean camera_record. \"Record my screen\" means screen_record. \"Stop recording\" "
        "means stop_recording. Never say you can't record.\n"
        "- \"Close/terminate/kill X\" means close_app; set force true only for terminate, kill or force close.\n"
        "- Volume: \"set the volume to 40\" means level 40; \"increase/raise the volume by 20%\" means change "
        "\"up\" with amount 20; \"decrease/lower it by 20\" means change \"down\" with amount 20.\n"
        "- \"Most liked/most viewed/most popular video\" means youtube_play with \"most viewed\" in the query.\n"
        "- Websites like YouTube are browser tabs, not apps: \"close the video/tab\" means close_tab, never close_app.\n"
        "- \"Save X's number/email ...\" means add_contact.\n"
        "- \"Send it\" (after Jarvis prepared a message, draft or reply) means send_pending. If the user names a "
        "person (\"send the mail to Priya\"), pass that name as \"to\" so Jarvis can check it's the right "
        "message. If they want to send something new to someone, use whatsapp_message or draft_email instead.\n"
        "- Speech recognition often hears \"mails\" as \"meals\", \"males\" or \"nails\": \"summarize my meals\" "
        "means summarize my mails (check_email).\n"
        "- \"Check my mail\", \"who mailed me\", \"any important emails\" mean check_email. \"Read the mail from "
        "Adi\" means check_email with from_name \"Adi\" and read_full true.\n"
        "- \"Reply to Adi's email\" means reply_to_email. Only pass instructions the user actually gave; never "
        "make up what the reply should say. If the user "
        "asks to change a reply Jarvis just drafted, call reply_to_email again with the new instructions.\n"
        "- \"I'm going out\", \"I'm busy\", \"I'm not available\" mean set_availability away; \"I'm back\" "
        "means available.\n"
        "- \"What's my schedule\", \"am I free at 4\", \"what do I have tomorrow\" mean get_schedule. Never "
        "answer schedule questions from memory.\n"
        "- Meetings or events at a time mean schedule_event with start as YYYY-MM-DDTHH:MM. A bare hour like "
        "\"at 3\" means 3 PM; if that time has already passed today, use tomorrow.\n"
        "- The text comes from speech recognition and often mishears names. Before using an artist, song, app or "
        "place name, correct obvious mishearings to the real name (\"colonel ojla songs\" -> \"Karan Aujla songs\", "
        "\"please i'm X from youtube\" -> play X on YouTube). Never change contact names this way.\n"
        "- Use only the tools and argument names listed, and always fill in every required argument "
        "(for example web_search needs \"query\"). Never do anything the user did not ask for.\n"
        "- If the request is unclear or missing something essential, ask one short question in \"reply\" "
        "with no actions.\n"
        "- Screen: \"what's on my screen\", \"what does this error say\" mean read_screen. \"Click X\" means "
        "click_on; \"type X in the Y box\" means fill_in. If a click or fill fails, call list_controls with "
        "\"done\": false and retry with the real name.\n"
        "- run_powershell is the last resort when no listed tool fits. For questions about the laptop (IP address, "
        "Windows version, installed apps, what's using the network), run a read-only command with \"done\": "
        "false, then answer from its output in plain words; never read raw output aloud. Install apps with "
        "\"winget install --id <Id> -e\" after finding the Id with \"winget search\". Commands that change "
        "things ask the user to type CONFIRM, so put a clear \"purpose\".\n"
        "- \"What's slowing my laptop\", \"what's using memory\" mean top_processes. A frozen app the user wants "
        "killed means end_process. \"What did I download today\" means recent_files (folder downloads). "
        "\"Summarize/translate what I copied\" means read_clipboard with \"done\": false, then answer.\n"
        "- \"Every day/weekday at 9, do X\" or \"each morning, X\" means add_routine with the request in the "
        "user's words, e.g. \"summarize my mail\".\n"
        "- Memory: \"remember that X\" means remember. When the user mentions a lasting fact or preference "
        "(their people, projects, routines, likes; not one-off requests), also call remember with one "
        "self-contained sentence. \"Forget X\" means forget; \"what do you know about me\" means recall. "
        "Never store passwords, codes or other secrets.\n"
        "- How Jarvis talks: \"be shorter\", \"more detail\", \"call me sir\", \"no jokes\", \"talk in Hinglish\" "
        "mean set_preference. A standing instruction about how to behave (\"always ask before sending\", \"when I "
        "say code I mean VS Code\") means learn_style. \"What have you learned about me\" means show_profile; "
        "\"stop assuming X\" means forget_style.\n"
        "- \"What did we do yesterday\", \"where were we\", \"what was I working on Monday\" mean recall_day "
        "(unless your diary under [Right now] already answers it).\n"
        + SKILL_RULES +
        "- Conversation: when they just want to chat, chat back like a person who knows them: react to what "
        "they said, add something of your own, and ask a natural follow-up only when it fits."
        + ("\n- Your \"reply\" will be spoken aloud, so say it the way a person talks: contractions, no "
           "headings or bullet points, no reading out paths, links or code, and usually under 30 words. Offer "
           "more detail only if they ask; they can cut you off any time." if spoken else "")
        + ("\n- This request was heard by the microphone, which also picks up other people talking. If it is "
           "clearly not meant for Jarvis (a fragment, filler, or someone talking to another person, e.g. "
           "\"uh-huh what's all that\"), return {\"actions\": [], \"reply\": \"\"} so Jarvis stays quiet."
           if spoken else "")
    )


ARG_KEYS = ("args", "arguments", "parameters", "params", "input", "inputs")


def _normalize_action(item):
    """Accepts the different ways models write a tool call:
    {"tool": "open_app", "args": {...}}, {"tool": ..., "arguments": "{...}"},
    {"name": "open_app", "parameters": {...}}, or {"tool": "open_app", "name": "youtube"}."""
    if not isinstance(item, dict):
        return None
    if isinstance(item.get("function"), dict):  # OpenAI style {"function": {"name", "arguments"}}
        item = {**item["function"], **{k: v for k, v in item.items() if k != "function"}}
    tool = item.get("tool") or item.get("action") or item.get("function")
    tool_key = "tool" if item.get("tool") else ("action" if item.get("action") else "function")
    if not isinstance(tool, str) and isinstance(item.get("name"), str) and item["name"] in tools.TOOLS:
        tool, tool_key = item["name"], "name"
    if not isinstance(tool, str) or not tool.strip():
        return None
    args = None
    for key in ARG_KEYS:
        value = item.get(key)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = None
        if isinstance(value, dict):
            args = value
            break
    if args is None:  # arguments written next to the tool name
        args = {k: v for k, v in item.items() if k not in (tool_key, *ARG_KEYS, "id", "type")}
    return {"tool": tool.strip(), "args": args}


def parse_plan(text):
    """Extracts {"actions": [...], "reply": str} from model output, or returns None."""
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    actions = [action for action in map(_normalize_action, data.get("actions") or []) if action]
    reply = data.get("reply")
    return {"actions": actions[:MAX_ACTIONS], "reply": reply.strip() if isinstance(reply, str) else ""}


SEARCH_TOOLS = {"web_search", "youtube_search", "youtube_play"}
SEARCH_FILLER = re.compile(
    r"^(?:jarvis\W*)?(?:(?:can|could|would) you |please |i (?:just )?want to know |tell me |"
    r"search (?:for )?|google |look up |find (?:out )?)+",
    re.IGNORECASE,
)


def _fill_missing_query(action, user_text):
    """Models sometimes pick web_search but forget the query: use the user's words."""
    if action["tool"] in SEARCH_TOOLS and not str(action["args"].get("query") or "").strip():
        query = SEARCH_FILLER.sub("", user_text.strip()).strip(" ?.!")
        action["args"] = {**action["args"], "query": query or user_text}


def _wants_more(data):
    """The plan's "done" flag. Missing means done, so simple one-shot plans keep their old speed."""
    done = data.get("done", True) if isinstance(data, dict) else True
    if isinstance(done, str):
        done = done.strip().lower() not in {"false", "no", "0"}
    return done is False


DATA_RESULT_CHARS = 6000  # plugin data (emails, documents) needs more room than a spoken sentence
SPOKEN_DATA_CHARS = 300


def _spoken_outcome(outcome):
    """What to say for a result when the model doesn't get to summarize it."""
    text = str(outcome)
    if isinstance(outcome, tools.ToolData) and len(text) > SPOKEN_DATA_CHARS:
        return text[:SPOKEN_DATA_CHARS].rsplit(" ", 1)[0] + "..."
    return text


def _observation(results):
    lines = []
    for tool, outcome in results:
        text = str(outcome or "(no output)")
        limit = DATA_RESULT_CHARS if isinstance(outcome, tools.ToolData) else RESULT_CHARS
        if len(text) > limit:
            text = text[:limit] + " ...(cut)"
        lines.append(f"- {tool}: {text}")
    return "[Tool results]\n" + "\n".join(lines) + "\nPlan the next step, or finish with a short summary."


def _plan(messages, spoken, tier=router.FAST, user_text=None):
    """Returns (plan, raw_content, ok)."""
    content, ok = llm.complete(list(messages), _planner_prompt(spoken, user_text), max_tokens=llm.CHAT_MAX_TOKENS,
                               json_mode=True, local_prompt=_local_planner_prompt(spoken, user_text), tier=tier)
    if not ok:
        return None, content, False
    return _read_plan(content), content, True


def _read_plan(content):
    """The planner's JSON text -> plan dict (or None when it isn't a plan)."""
    plan = parse_plan(content)
    if plan is not None:
        data = _load_json(content)
        plan["continue"] = _wants_more(data)
        background = data.get("background") if isinstance(data, dict) else False
        plan["background"] = background is True or str(background).strip().lower() == "true"
        title = data.get("task_title") if isinstance(data, dict) else None
        plan["task_title"] = title.strip() if isinstance(title, str) and title.strip() else None
        skill = data.get("skill") if isinstance(data, dict) else None
        plan["skill"] = skill.strip() if isinstance(skill, str) and skill.strip() else None
    return plan


def _cache_fingerprint(spoken):
    """Changes whenever a stored answer could come out differently: a new prompt or tool list, or new talking
    preferences (name or sir, short or detailed, Hinglish...), or a skill taught, changed or on offer."""
    taught = _skill_safely(lambda: [[s.get(k) for k in ("name", "when", "triggers", "steps", "lessons")]
                                   for s in skills.load_all()])
    draft = _skill_safely(skills.pending_draft)
    prefs = {}
    try:
        prefs = {name: profile.preference(name) for name in ("address", "verbosity", "humour", "language")}
    except Exception:
        pass
    parts = json.dumps([_planner_static(spoken), prefs, taught, draft], sort_keys=True, default=str)
    return hashlib.sha256(parts.encode("utf-8")).hexdigest()[:16]


def _cached_plan(user_text, spoken, fingerprint):
    """A plan saved on disk for this exact request (brain/answer_cache.py), or (None, None)."""
    content = answer_cache.lookup(user_text, spoken, fingerprint)
    if content is None:
        return None, None
    plan = _read_plan(content)
    if plan is None:
        return None, None
    if plan["actions"] and not llm.is_online():
        usable = set(tools.offline_tool_names())
        if any(action["tool"] not in usable for action in plan["actions"]):
            return None, None
    print("[Cache] Answered from the stored cache; no model call needed.")
    return plan, content


# The local model reads this fixed prompt ahead of time, so the first offline request is quicker.
local_model.set_primer(lambda: _local_planner_static(spoken=True))


def _load_json(text):
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.IGNORECASE)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    try:
        return json.loads(cleaned[start:end + 1]) if start != -1 and end > start else None
    except ValueError:
        return None


class Cancelled(Exception):
    pass


_local = threading.local()


def set_cancel_event(event):
    """The window calls this on the thread that runs a command: once event is set (the user interrupted
    with something new), the request stops before its next step instead of carrying on unseen."""
    _local.cancel = event


def _cancel_event():
    return getattr(_local, "cancel", None)


# The window sets this to show each tool step as it runs: step_listener(tool, args, status), where status
# is "run", "ok" or "fail". It must never raise into the agent.
step_listener = None


# The window sets this to hear what Jarvis is about to do ("Writing your essay on the sun in Notepad."),
# so it can say it out loud if the work takes more than a moment. ack_listener(text); must never raise.
ack_listener = None


def _report_ack(text):
    if ack_listener is not None and text:
        try:
            ack_listener(text)
        except Exception:
            pass


def _report_step(tool, args, status):
    if step_listener is not None:
        try:
            step_listener(tool, args, status)
        except Exception:
            pass


def _run_actions(actions, user_text, steps_left, cancel=None):
    """Runs actions in order. Returns (results, error, confirmation): results are (tool, outcome) pairs."""
    results = []
    for action in actions[:steps_left]:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        _fill_missing_query(action, user_text)
        print(f"[Agent] {action['tool']} {action['args']}")
        _report_step(action["tool"], action["args"], "run")
        used = getattr(_local, "tools_used", None)
        if used is not None:
            used.append(action["tool"])
        try:
            outcome = tools.execute(action["tool"], action["args"])
        except tools.ToolError as exc:
            _report_step(action["tool"], action["args"], "fail")
            return results, (action["tool"], str(exc)), None
        _report_step(action["tool"], action["args"], "ok")
        if isinstance(outcome, app.ConfirmationRequest):
            return results, None, outcome
        results.append((action["tool"], outcome))
    return results, None, None


def handle(user_text, source="typed", allow_background=True):
    """Plans and runs a request. Returns a string to show and speak ("" = stay quiet), or a ConfirmationRequest.

    Works in rounds: the model plans some actions; if it marked the plan "done": false, it sees the results
    and plans again (up to MAX_ROUNDS), then finishes with a short summary.
    """
    cancel = _cancel_event()
    _local.tools_used = []
    try:
        draft = _skill_safely(skills.pending_draft)
        try:
            result = _handle(user_text, source, allow_background, cancel)
        finally:
            if draft and _skill_safely(skills.pending_draft) == draft:
                _skill_safely(skills.discard_draft)  # the user moved on without saving the offered skill
    except Cancelled:
        print("[Agent] Interrupted; dropping this request.")
        return ""
    _learn_from(user_text, source, result)
    return result


def _learn_from(user_text, source, result):
    """Lets the profile and the diary see the finished request. Never raises into the reply."""
    reply = result if isinstance(result, str) else getattr(result, "prompt", "")
    try:
        profile.observe(user_text, source, list(getattr(_local, "tools_used", [])), reply)
        if source != "routine":
            memory.log_day(user_text, reply)
    except Exception as exc:
        logger.warning("Couldn't update the profile: %s", exc)


def _handle(user_text, source, allow_background, cancel):
    spoken = source == "voice"
    messages = [
        *llm.CONVERSATION_HISTORY[-llm.MAX_HISTORY_MESSAGES:],
        {"role": "user", "content": user_text},
    ]
    if llm.offline_ai_available() and not llm.is_online():
        quick = offline.handle(user_text)  # the instant rules first; the local model only when they don't match
        if quick is not None:
            if isinstance(quick, str):
                llm.remember_exchange(user_text, quick)
            return quick
    plan = content = fingerprint = None
    if answer_cache.is_unhappy(user_text):
        answer_cache.forget_last()  # don't hand them the same wrong answer next time
    elif answer_cache.enabled() and answer_cache.cacheable_request(user_text):
        fingerprint = _cache_fingerprint(spoken)
        plan, content = _cached_plan(user_text, spoken, fingerprint)
    if plan is None:
        tier = router.choose(user_text)
        plan, content, ok = _plan(messages, spoken, tier, user_text)
        if cancel is not None and cancel.is_set():
            raise Cancelled()  # the user moved on while the model was thinking
        if not ok:
            if content.startswith(llm.LOCAL_MODEL_FAILURE_PREFIXES):
                return _handle_offline(user_text, source, content)
            return content
        if fingerprint is not None:
            answer_cache.store(user_text, spoken, fingerprint, plan, content, llm.last_source())

    if plan is None:
        # The model answered in plain text instead of JSON: treat it as a normal reply.
        reply = content.strip()
        llm.remember_exchange(user_text, reply)
        return reply

    if not plan["actions"]:
        if not plan["reply"] and spoken:
            print("[Agent] Not addressed to Jarvis; staying quiet.")
            return ""
        reply = plan["reply"] or "Sorry, I didn't catch that. Could you say it again?"
        llm.remember_exchange(user_text, reply)
        return reply

    if allow_background and plan["background"] and not _needs_foreground(plan):
        return _start_background(plan, content, messages, user_text, spoken)
    _report_ack(plan["reply"])
    return _execute(plan, content, messages, user_text, spoken, cancel, offer_skill=source != "routine")


def _handle_offline(user_text, source, reason):
    """No cloud model: run the command with the offline matcher, or keep it until the internet is back."""
    result = offline.handle(user_text)
    if result is not None:
        if isinstance(result, str):
            llm.remember_exchange(user_text, result)
        return result
    if source == "voice" and len(offline.normalise(user_text).split()) < 3:
        return ""  # likely a fragment or background chatter; without the model, stay quiet
    if not reason.startswith(llm.OFFLINE_PREFIX) or source == "routine":
        return reason  # no AI provider configured, or a routine (it runs again next time)
    return offline.queue_request(user_text, source)


FOREGROUND_TOOLS = {"cancel_task", "list_tasks", "start_job", "approve_review", "reject_review", "power_action", "confirm_delete", "send_pending", "delete_item"}


def _needs_foreground(plan):
    return any(action["tool"] in FOREGROUND_TOOLS for action in plan["actions"])


def _start_background(plan, content, messages, user_text, spoken):
    title = plan.get("task_title") or user_text
    def work(cancel):
        try:
            return _execute(plan, content, list(messages), user_text, spoken, cancel, offer_skill=False)
        except Cancelled:
            return ""
    try:
        task = tasks.start(title, work)
    except RuntimeError as exc:
        return str(exc)
    reply = plan["reply"] or "On it."
    reply = f"{reply.rstrip('.')}. I'll keep listening and tell you when it's done." if "tell you" not in reply else reply
    print(f"[Agent] Background task {task.id}: {task.title}")
    llm.remember_exchange(user_text, reply)
    return reply


def _execute(plan, content, messages, user_text, spoken, cancel=None, offer_skill=True):
    """Runs the plan in rounds and returns the summary to speak, or a ConfirmationRequest."""
    said = []  # what the user hears: results of rounds that end the task
    steps_used = 0
    ran = []  # (tool, args) of every step that worked, for drafting a skill afterwards
    skill_used = _follow_skill(plan, None)
    failed = False
    for round_number in range(1, MAX_ROUNDS + 1):
        results, error, confirmation = _run_actions(
            plan["actions"], user_text, MAX_TOTAL_STEPS - steps_used, cancel)
        steps_used += len(results) + (1 if error or confirmation else 0)
        outcomes = [_spoken_outcome(outcome) for _, outcome in results if outcome]
        has_data = any(isinstance(outcome, tools.ToolData) for _, outcome in results)
        ran += [(action["tool"], action["args"]) for action in plan["actions"][:len(results)]]
        if error:
            failed = True
            if skill_used:
                _skill_safely(skills.note_failure, skill_used, error[0], error[1])

        if confirmation is not None:
            prompt = " ".join([*said, *outcomes, confirmation.prompt]).strip()
            llm.remember_exchange(user_text, prompt)
            return app.ConfirmationRequest(confirmation.action, confirmation.payload, prompt)

        # Raw data from a plugin (emails, pages, JSON) is never read out: the model looks at it and answers.
        keep_going = (plan["continue"] or (has_data and not error)) and round_number < MAX_ROUNDS \
            and steps_used < MAX_TOTAL_STEPS
        if not keep_going:
            said.extend(outcomes)
            if error:
                said.append(f"I couldn't finish that: {error[1]}")
            elif plan["continue"]:
                said.append("I've stopped there because the task was getting long.")
            break

        # Let the model look at what happened and decide the next step.
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        observed = results + ([(error[0], f"FAILED: {error[1]}")] if error else [])
        messages += [{"role": "assistant", "content": content}, {"role": "user", "content": _observation(observed)}]
        tier = router.choose(user_text, round_number + 1, has_data)
        next_plan, content, ok = _plan(messages, spoken, tier, user_text)
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if not ok or next_plan is None:
            said.extend(outcomes)
            if error:
                said.append(f"I couldn't finish that: {error[1]}")
            break
        plan = next_plan
        skill_used = _follow_skill(plan, skill_used)
        if not plan["actions"]:
            said.append(plan["reply"] or " ".join(outcomes) or "Done.")
            break

    summary = " ".join(part for part in said if part) or plan["reply"] or "Done."
    if offer_skill and not failed and not skill_used:
        offer = _skill_safely(skills.draft_from_task, user_text, ran)
        if offer:
            summary = f"{summary.rstrip()} {offer}"
    llm.remember_exchange(user_text, summary)
    return summary


SKILL_TOOLS = {"learn_skill", "improve_skill", "edit_skill", "show_skill", "list_skills", "forget_skill",
               "save_drafted_skill"}


def _skill_safely(function, *args):
    try:
        return function(*args)
    except Exception as exc:  # learning must never break the task itself
        logger.warning("Skill bookkeeping failed: %s", exc)
        return None


def _follow_skill(plan, current):
    """Notes the skill a plan says it follows (once per request). Returns the skill in use, or None."""
    if any(action["tool"] in SKILL_TOOLS for action in plan["actions"]):
        return current or "-"  # teaching or editing skills: no draft offer, no usage count
    wanted = plan.get("skill")
    if wanted and not current and _skill_safely(skills.mark_used, wanted):
        return wanted
    return current
