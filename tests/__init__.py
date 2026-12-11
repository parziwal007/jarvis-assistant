import os

# Keep tests away from a real Ollama on this machine: with Gemma installed, any test that falls through to
# the local model would wait for (or time out on) a real model. Tests that need it patch it themselves.
os.environ.setdefault("JARVIS_LOCAL_MODEL", "off")
