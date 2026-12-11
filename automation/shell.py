"""PowerShell for anything Jarvis has no tool for.

Read-only commands (Get-*, ipconfig, winget list...) run straight away. Everything else becomes a
ConfirmationRequest, so it only runs after the user types CONFIRM. Commands that touch secrets are refused.
"""
import os
import re
import subprocess

TIMEOUT_SECONDS = 60
OUTPUT_CHARS = 3000

SAFE_VERBS = ("get-", "test-", "measure-", "select-", "where-", "sort-", "format-", "group-", "convertto-",
              "resolve-", "find-")
SAFE_COMMANDS = {
    "out-string", "ipconfig", "systeminfo", "whoami", "hostname", "tasklist", "netstat", "ping", "nslookup",
    "driverquery", "ver", "dir", "ls", "gci", "gps", "ps", "cat", "type", "echo", "write-output", "foreach-object",
    "%", "?", "gc", "pwd", "date", "tracert", "pathping",
}
SAFE_SUBCOMMANDS = {
    "winget": {"list", "search", "show", "--version", "upgrade"},  # bare "winget upgrade" only lists updates
    "powercfg": {"/batteryreport", "/list", "/l", "/getactivescheme", "/a", "/energy"},
    "netsh": {"show"},
}
SECRET_WORDS = re.compile(
    r"\.env\b|id_rsa|\.ssh\b|password|passwd|credential|secret|token|api[_-]?key|cookies|login data|"
    r"vault|\.kdbx|jarvis_password|convertfrom-securestring|get-credential",
    re.IGNORECASE,
)
DANGEROUS = re.compile(
    r"[>]|`|\$\(|\binvoke-expression\b|\biex\b|\bstart-process\b|\binvoke-webrequest\b|\biwr\b|\bcurl\b|"
    r"\bwget\b|-encodedcommand|\bset-|\bremove-|\bnew-|\bstop-|\bclear-|\brestart-|\bformat-volume\b|"
    r"\bdel\b|\brm\b|\brd\b|\bmove-|\bcopy-|\brename-|\binvoke-",
    re.IGNORECASE,
)


class ShellError(Exception):
    pass


def _segments(command):
    return [part.strip() for part in re.split(r"[;|&\n]+", command) if part.strip()]


def is_read_only(command):
    """True only when every statement/pipeline stage is a known read-only command."""
    if not command.strip() or DANGEROUS.search(command):
        return False
    for segment in _segments(command):
        words = segment.split()
        first = words[0].lower()
        if first in SAFE_SUBCOMMANDS:
            if len(words) < 2 or words[1].lower() not in SAFE_SUBCOMMANDS[first]:
                return False
            if first == "winget" and words[1].lower() == "upgrade" and len(words) > 2:
                return False
            continue
        if first in SAFE_COMMANDS or first.startswith(SAFE_VERBS):
            continue
        return False
    return True


def check(command):
    command = str(command or "").strip()
    if not command:
        raise ShellError("Which command should I run?")
    if SECRET_WORDS.search(command):
        raise ShellError("I won't run commands that read or change passwords, keys or other secrets.")
    return command


def run(command):
    """Runs a PowerShell command and returns its output as text (cut to OUTPUT_CHARS)."""
    if os.name != "nt":
        raise ShellError("PowerShell commands only run on Windows.")
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ShellError(f"The command took longer than {TIMEOUT_SECONDS} seconds, so I stopped it.") from exc
    output = (result.stdout or "").strip()
    errors = (result.stderr or "").strip()
    text = output
    if result.returncode != 0 or (errors and not output):
        text = f"{output}\nError (exit {result.returncode}): {errors}".strip()
    if len(text) > OUTPUT_CHARS:
        text = text[:OUTPUT_CHARS] + "\n...(output cut)"
    return text or "The command ran with no output."
