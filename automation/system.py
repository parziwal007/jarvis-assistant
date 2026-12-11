"""Laptop state and settings: busy processes, disk space, network, dark mode, Wi-Fi/Bluetooth, clipboard."""
import os
import re
import subprocess
import time

import psutil


class SystemError_(Exception):
    """A user-facing failure."""


def _require_windows(what):
    if os.name != "nt":
        raise SystemError_(f"{what} only works on Windows.")


def _powershell(script, env=None, timeout=30):
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, timeout=timeout, env={**os.environ, **(env or {})},
                            check=False)
    return (result.stdout or "").strip(), (result.stderr or "").strip(), result.returncode


# ------------------------------------------------------------------ processes
def _gb(value):
    return f"{value / 1024 ** 3:.1f} GB"


def top_processes(by="cpu", count=5):
    """The apps using the most CPU or memory, with all of one app's processes added together."""
    by = "memory" if str(by).lower() in {"memory", "ram", "mem"} else "cpu"
    count = max(1, min(int(count or 5), 10))
    processes = list(psutil.process_iter(["name", "memory_info"]))
    if by == "cpu":
        for process in processes:
            try:
                process.cpu_percent(None)
            except (psutil.Error, OSError):
                pass
        time.sleep(0.6)
    totals = {}
    for process in processes:
        try:
            name = (process.info.get("name") or "").removesuffix(".exe")
            if not name or name.lower() in {"system idle process", "idle"}:
                continue
            value = process.cpu_percent(None) / (psutil.cpu_count() or 1) if by == "cpu" else \
                process.info["memory_info"].rss
        except (psutil.Error, OSError, AttributeError, TypeError):
            continue
        totals[name] = totals.get(name, 0) + value
    ranked = sorted(totals.items(), key=lambda item: item[1], reverse=True)[:count]
    if not ranked:
        return "I couldn't read the running apps."
    if by == "cpu":
        parts = [f"{name} {value:.0f}%" for name, value in ranked]
        return f"CPU is at {psutil.cpu_percent(0.2):.0f}%. Busiest apps: " + ", ".join(parts) + "."
    memory = psutil.virtual_memory()
    parts = [f"{name} {_gb(value)}" for name, value in ranked]
    return f"Memory is {memory.percent:.0f}% used. Biggest apps: " + ", ".join(parts) + "."


def disk_space():
    lines = []
    for partition in psutil.disk_partitions(all=False):
        if "cdrom" in partition.opts or not partition.fstype:
            continue
        try:
            usage = psutil.disk_usage(partition.mountpoint)
        except (PermissionError, OSError):
            continue
        label = partition.device.rstrip("\\/") or partition.mountpoint
        lines.append(f"{label} has {_gb(usage.free)} free of {_gb(usage.total)}")
    return ("; ".join(lines) + ".") if lines else "I couldn't read your drives."


def network_info():
    addresses = []
    stats = psutil.net_if_stats()
    for name, entries in psutil.net_if_addrs().items():
        if not stats.get(name) or not stats[name].isup:
            continue
        for entry in entries:
            if getattr(entry.family, "name", "") == "AF_INET" and not entry.address.startswith(("127.", "169.254.")):
                addresses.append(f"{name} {entry.address}")
    wifi = ""
    if os.name == "nt":
        try:
            output = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True,
                                    timeout=10, check=False).stdout
            match = re.search(r"^\s*SSID\s*:\s*(.+)$", output, re.MULTILINE)
            signal = re.search(r"^\s*Signal\s*:\s*(\d+)%", output, re.MULTILINE)
            if match:
                wifi = f"Connected to Wi-Fi {match.group(1).strip()}" + (
                    f" at {signal.group(1)}% signal. " if signal else ". ")
        except (OSError, subprocess.SubprocessError):
            pass
    if not addresses:
        return wifi + "You don't seem to be connected to a network."
    return wifi + "IP address: " + ", ".join(addresses) + "."


# ------------------------------------------------------------------ settings
def set_dark_mode(on):
    _require_windows("Dark mode")
    import winreg

    value = 0 if on else 1
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, value)
        winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, value)
    return f"Dark mode is {'on' if on else 'off'}."


RADIO_SCRIPT = r"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
Function Await($WinRtTask, $ResultType) {
  $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
  $netTask = $asTask.Invoke($null, @($WinRtTask))
  $netTask.Wait(-1) | Out-Null
  $netTask.Result
}
[Windows.Devices.Radios.Radio,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Radios.RadioAccessStatus,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Radios.RadioState,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus]) | Out-Null
$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
$radio = $radios | Where-Object { $_.Kind -eq $env:JARVIS_RADIO } | Select-Object -First 1
if (-not $radio) { Write-Output 'NO_RADIO'; exit }
Write-Output (Await ($radio.SetStateAsync($env:JARVIS_STATE)) ([Windows.Devices.Radios.RadioAccessStatus]))
"""


def set_radio(kind, on):
    _require_windows("Turning radios on and off")
    key = str(kind or "").lower().replace("-", "").replace(" ", "")
    radio = {"wifi": "WiFi", "wlan": "WiFi", "bluetooth": "Bluetooth", "bt": "Bluetooth"}.get(key)
    if radio is None:
        raise SystemError_("Say Wi-Fi or Bluetooth.")
    output, errors, _ = _powershell(RADIO_SCRIPT, {"JARVIS_RADIO": radio, "JARVIS_STATE": "On" if on else "Off"})
    label = "Wi-Fi" if radio == "WiFi" else "Bluetooth"
    if "NO_RADIO" in output:
        raise SystemError_(f"I couldn't find a {label} adapter on this laptop.")
    if "Allowed" not in output:
        raise SystemError_(f"Windows didn't let me change {label}. {errors[:150]}".strip())
    return f"{label} is {'on' if on else 'off'}."


# ------------------------------------------------------------------ clipboard
def read_clipboard():
    _require_windows("The clipboard")
    output, _, _ = _powershell("Get-Clipboard -Raw", timeout=10)
    if not output:
        return "The clipboard is empty or doesn't hold text."
    return output[:4000] + (" ...(cut)" if len(output) > 4000 else "")


def copy_to_clipboard(text):
    _require_windows("The clipboard")
    _, errors, code = _powershell("Set-Clipboard -Value $env:JARVIS_CLIP", {"JARVIS_CLIP": str(text)}, timeout=10)
    if code != 0:
        raise SystemError_(f"I couldn't copy that: {errors[:150]}")
    return "Copied to the clipboard."
