import os

# Keep tests away from a real Ollama on this machine: with Gemma installed, any test that falls through to
# the local model would wait for (or time out on) a real model. Tests that need it patch it themselves.
os.environ.setdefault("JARVIS_LOCAL_MODEL", "off")

# Tests run real requests through the agent, which teaches the profile and writes the diary: keep those files
# out of the project folder (and out of the user's real profile).
import tempfile as _tempfile

_scratch = _tempfile.mkdtemp(prefix="jarvis-tests-")
os.environ.setdefault("JARVIS_PROFILE_FILE", os.path.join(_scratch, "profile.json"))
os.environ.setdefault("JARVIS_DIARY_FILE", os.path.join(_scratch, "diary.json"))
os.environ.setdefault("JARVIS_REFLECT", "off")  # no background model calls that would eat a test's mocked replies

# The real .env sets a password, and main.py loads it: without this, every test that goes through
# main.handle_command meets the lock screen instead of the command it is testing.
os.environ["JARVIS_PASSWORD_HASH"] = ""

# On Windows the temp folder lives under AppData, which the file tools rightly refuse to touch as a system
# location. Give the tests a temp folder in the user's home instead, and remove it when they finish.
if "appdata" in {part.casefold() for part in __import__("pathlib").Path(_tempfile.gettempdir()).parts}:
    import atexit as _atexit
    import shutil as _shutil

    _home_tmp = os.path.join(os.path.expanduser("~"), ".jarvis-test-tmp")
    os.makedirs(_home_tmp, exist_ok=True)
    _tempfile.tempdir = _home_tmp
    _atexit.register(_shutil.rmtree, _home_tmp, True)

# The stored answer cache would let one test's mocked reply answer another test's identical request.
# tests/test_answer_cache.py turns it on for itself.
os.environ.setdefault("JARVIS_ANSWER_CACHE", "off")
os.environ.setdefault("JARVIS_CACHE_FILE", os.path.join(_scratch, "answer_cache.sqlite3"))
