"""Adds a "Jarvis" shortcut to the Desktop and the Start menu, so Jarvis opens with one click.

    .venv\\Scripts\\python.exe make_shortcut.py           add the shortcuts
    .venv\\Scripts\\python.exe make_shortcut.py --remove  take them away again

The shortcut runs jarvis_launch.pyw with the project's own .venv (pythonw, so no console window).
Nothing runs at login and nothing stays in the background: Jarvis only starts when you click it.
No admin rights are needed; the shortcuts are only for your Windows account.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = "Jarvis"


def _powershell(script):
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout.strip()


def shortcut_folders():
    """The real Desktop (also when OneDrive moved it) and the Start menu's Programs folder."""
    out = _powershell("[Environment]::GetFolderPath('Desktop'); [Environment]::GetFolderPath('Programs')")
    return [line.strip() for line in out.splitlines() if line.strip()]


def pythonw_path():
    for candidate in (
        os.path.join(HERE, ".venv", "Scripts", "pythonw.exe"),
        os.path.join(os.path.dirname(sys.executable), "pythonw.exe"),
    ):
        if os.path.exists(candidate):
            return candidate
    raise FileNotFoundError("Couldn't find pythonw.exe. Run this with the .venv Python.")


def _quote(text):
    return text.replace("'", "''")


def add():
    target = pythonw_path()
    launcher = os.path.join(HERE, "jarvis_launch.pyw")
    icon = os.path.join(HERE, "assets", "jarvis.ico")
    made = []
    for folder in shortcut_folders():
        path = os.path.join(folder, NAME + ".lnk")
        _powershell(
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut('" + _quote(path) + "');"
            "$s.TargetPath = '" + _quote(target) + "';"
            "$s.Arguments = '\"" + _quote(launcher) + "\"';"
            "$s.WorkingDirectory = '" + _quote(HERE) + "';"
            "$s.IconLocation = '" + _quote(icon) + ",0';"
            "$s.Description = 'Open Jarvis';"
            "$s.Save()"
        )
        made.append(path)
    return made


def remove():
    removed = []
    for folder in shortcut_folders():
        path = os.path.join(folder, NAME + ".lnk")
        if os.path.exists(path):
            os.remove(path)
            removed.append(path)
    return removed


if __name__ == "__main__":
    if os.name != "nt":
        sys.exit("Shortcuts can only be made on Windows.")
    if "--remove" in sys.argv[1:]:
        gone = remove()
        print("Removed:\n  " + "\n  ".join(gone) if gone else "No Jarvis shortcuts were found.")
    else:
        for made_path in add():
            print("Created " + made_path)
        print("Double-click Jarvis on your Desktop, or search 'Jarvis' in the Start menu.")
