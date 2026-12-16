"""Picks how much brain a request needs: the fast model for quick chat and simple commands, the smart
model for anything that takes real thinking (multi-step plans, code, explaining, deciding, writing).

No model call is spent on the choice: it is a few cheap rules over the words of the request, so a simple
"open Spotify" stays as fast as before.

JARVIS_ROUTING: auto (default), fast (always the fast model) or smart (always the smart model).
"""
import os
import re

FAST, SMART = "fast", "smart"

# Quick commands that never need the bigger model, however they are phrased.
_SIMPLE_START = re.compile(
    r"^(?:(?:hey |ok |okay )?jarvis\W*)?(?:please |can you |could you |just )*"
    r"(?:open|close|play|pause|resume|stop|skip|mute|unmute|volume|set (?:the )?volume|turn (?:up|down|on|off)|"
    r"lock|sleep|shut ?down|restart|take a screenshot|screenshot|what(?:'s| is) the time|time|date|"
    r"remind me|start recording|stop recording|send it|yes|no|cancel|thanks|thank you|hi|hello|hey|"
    # everyday laptop and file chores: one tool call, never worth the slower model
    r"create|make (?:a |me a )?(?:new )?(?:folder|file|note)|new folder|move|copy|rename|delete|find|search|"
    r"show me|go to|set (?:the )?brightness|brightness|wi-?fi|bluetooth|dark mode|zip|unzip|empty)\b",
    re.IGNORECASE,
)

# Words that usually mean "think this through".
_THINKING = re.compile(
    r"\b(?:why|explain|how (?:do|does|can|should|would|to)|what(?:'s| is) the (?:best|difference)|compare|"
    r"versus|vs\.?|pros and cons|should i|help me (?:decide|choose|plan|figure|understand|write|fix)|plan|"
    r"strategy|analy[sz]e|research|summari[sz]e|review|debug|bug|error|fix (?:the|my|this)|code|script|"
    r"function|algorithm|step by step|think|reason|figure out|brainstorm|ideas? for|essay|report|"
    r"go through|organi[sz]e|clean up|then|after that|and also|every|each)\b",
    re.IGNORECASE,
)

# The user asking for a better answer than the last one.
_PUSH_HARDER = re.compile(
    r"\b(?:think (?:harder|again|carefully)|are you sure|that's wrong|that is wrong|not what i (?:asked|meant)|"
    r"try again|do better|more detail|in detail|go deeper)\b",
    re.IGNORECASE,
)

LONG_REQUEST_WORDS = 22


def mode():
    value = os.getenv("JARVIS_ROUTING", "auto").strip().lower()
    return value if value in {FAST, SMART} else "auto"


def choose(user_text, round_number=1, saw_data=False):
    """Returns FAST or SMART for one planning call.

    round_number > 1 means the agent is looking at tool results to plan the next step: that is where a
    multi-step job needs judgement, so later rounds of a job that already needed several rounds go smart.
    saw_data means a tool returned raw data (emails, documents) for the model to read and summarize.
    """
    forced = mode()
    if forced != "auto":
        return forced
    text = " ".join(str(user_text or "").split())
    if not text:
        return FAST
    if _PUSH_HARDER.search(text):
        return SMART
    if saw_data or round_number >= 3:
        return SMART
    words = len(text.split())
    if (_SIMPLE_START.match(text) and words <= 12
            and not re.search(r"\b(?:and then|after that|then|every|each)\b", text, re.I)):
        return FAST
    if words >= LONG_REQUEST_WORDS:
        return SMART
    if _THINKING.search(text) and words >= 4:
        return SMART
    return FAST
