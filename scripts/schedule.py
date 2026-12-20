#!/usr/bin/env python3
"""Run the money leak scan by itself once a month, or stop it.

    PY scripts/schedule.py install   start the monthly schedule (safe to run again)
    PY scripts/schedule.py remove    stop it and remove it
    PY scripts/schedule.py status    say what is scheduled

The day and time come from the member's settings.json: "schedule": {"day": 2, "time": "09:00"}.
After changing them, run `install` again.

Mac: one launchd agent in ~/Library/LaunchAgents (it runs while you are logged in, and a
run missed while the Mac slept happens when it wakes). Windows: one Task Scheduler task for
your user. Linux: prints the crontab line.

The job only runs this folder's own leak_watch.py, which is read only: it scans the
transactions already added and sends the alert if one is turned on. It always runs the
files in this folder, so it picks up every update by itself.
Standard library only. MONEY_LEAK_WATCH_LABEL changes the job name and --no-load writes the
file without starting it (both for tests).
"""
from __future__ import annotations

import argparse
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# ".monthly" keeps this apart from any older hand-made job named com.solnest.money-leak-watch.
LABEL = os.environ.get("MONEY_LEAK_WATCH_LABEL") or "com.solnest.money-leak-watch.monthly"
TASK = "Solnest Money Leak Watch"


def _when() -> tuple[int, int, int]:
    """(day of month, hour, minute) from the member's settings."""
    import leak_watch
    try:
        s = leak_watch.load_settings(leak_watch.home_dir()).get("schedule") or {}
    except leak_watch.SetupError as e:
        raise SystemExit(f"[schedule] {e}")
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(s.get("time", "09:00")))
    try:
        day = int(s.get("day", 2))
    except (TypeError, ValueError):
        day = 0
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise SystemExit(f"[schedule] '{s.get('time')}' is not a time like 09:00. Fix it in settings.json and run this again.")
    if not 1 <= day <= 28:
        raise SystemExit("[schedule] the day must be 1 to 28. Fix it in settings.json and run this again.")
    return day, int(m.group(1)), int(m.group(2))


def _python_txt() -> str:
    try:
        return (ROOT / "bin" / "python.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _say(day: int, h: int, m: int) -> str:
    return f"day {day} of every month at {h:02d}:{m:02d}"


# ── macOS ──────────────────────────────────────────────────────────────
def _plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _launchctl(*args: str) -> int:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True).returncode


def mac_install(load: bool) -> None:
    day, h, m = _when()
    launcher = ROOT / "bin" / "py"
    if not launcher.is_file():
        raise SystemExit("[schedule] bin/py is missing. Run the installer again (bash install.sh).")
    (ROOT / "logs").mkdir(exist_ok=True)
    plist = _plist()
    plist.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "Label": LABEL,
        "ProgramArguments": ["/bin/sh", str(launcher), "-u", str(ROOT / "leak_watch.py")],
        "WorkingDirectory": str(ROOT),
        "StartCalendarInterval": {"Day": day, "Hour": h, "Minute": m},
        "EnvironmentVariables": {"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                 "HOME": str(Path.home())},
        "ProcessType": "Background",
        "StandardOutPath": str(ROOT / "logs" / "schedule-stdout.log"),
        "StandardErrorPath": str(ROOT / "logs" / "schedule-stderr.log"),
    }
    with plist.open("wb") as f:
        plistlib.dump(data, f)
    if load:
        target = f"gui/{os.getuid()}"
        _launchctl("bootout", f"{target}/{LABEL}")
        if _launchctl("bootstrap", target, str(plist)) != 0:
            raise SystemExit(f"[schedule] macOS would not load {plist.name}. Nothing is scheduled.")
        _launchctl("enable", f"{target}/{LABEL}")
    print(f"[schedule] on: {_say(day, h, m)}" + ("" if load else " (written, not started)"))


def mac_remove() -> None:
    _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    _plist().unlink(missing_ok=True)
    print("[schedule] stopped and removed")


def mac_status() -> int:
    if not _plist().is_file():
        print("[schedule] not scheduled")
        return 1
    with _plist().open("rb") as f:
        data = plistlib.load(f)
    c = data.get("StartCalendarInterval", {})
    loaded = _launchctl("print", f"gui/{os.getuid()}/{LABEL}") == 0
    here = data.get("WorkingDirectory") == str(ROOT)
    print(f"[schedule] on: {_say(c.get('Day', 0), c.get('Hour', 0), c.get('Minute', 0))}"
          + ("" if loaded else " (NOT loaded: run install again)")
          + ("" if here else f" (points at another folder: {data.get('WorkingDirectory')})"))
    return 0 if loaded else 1


# ── Windows ────────────────────────────────────────────────────────────
def win_install(load: bool) -> None:
    day, h, m = _when()
    py = Path(_python_txt() or sys.executable)
    pyw = py.with_name("pythonw.exe")       # no console window flashing up
    exe = pyw if pyw.is_file() else py
    cmd = ["schtasks", "/Create", "/F", "/SC", "MONTHLY", "/D", str(day), "/ST", f"{h:02d}:{m:02d}",
           "/TN", TASK, "/TR", f'"{exe}" "{ROOT / "leak_watch.py"}"']
    if load:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"[schedule] Windows would not create the task: {(r.stderr or r.stdout).strip()[:300]}")
    print(f"[schedule] on: {_say(day, h, m)}" + ("" if load else " (not created)"))


def win_remove() -> None:
    subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK], capture_output=True, text=True)
    print("[schedule] stopped and removed")


def win_status() -> int:
    r = subprocess.run(["schtasks", "/Query", "/TN", TASK], capture_output=True, text=True)
    print("[schedule] on" if r.returncode == 0 else "[schedule] not scheduled")
    return 0 if r.returncode == 0 else 1


# ── anything else ──────────────────────────────────────────────────────
def other(_load: bool = True) -> None:
    day, h, m = _when()
    print("[schedule] This computer is not a Mac or Windows. Add this line to your crontab (crontab -e):")
    print(f'{m} {h} {day} * * cd "{ROOT}" && bin/py leak_watch.py >> logs/cron.log 2>&1')


def main() -> int:
    ap = argparse.ArgumentParser(description="Schedule the monthly money leak scan.")
    ap.add_argument("action", choices=["install", "remove", "status"])
    ap.add_argument("--no-load", action="store_true", help="write the job file only (tests)")
    args = ap.parse_args()
    mac, win = sys.platform == "darwin", os.name == "nt"
    if args.action == "install":
        (mac_install if mac else win_install if win else other)(not args.no_load)
    elif args.action == "remove":
        (mac_remove if mac else win_remove if win else lambda: print("[schedule] remove the line from your crontab"))()
    else:
        return mac_status() if mac else win_status() if win else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
