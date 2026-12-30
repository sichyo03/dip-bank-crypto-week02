#!/usr/bin/env python3
"""Watchdog for the dip-bank-crypto-desk live bot.

Checks work/heartbeat.txt; if it is missing or older than STALE_SEC
(default 900s) and no bot process holds work/bot.lock, starts a single
run_bot.py instance. Never starts a duplicate: the bot's own lock file
is the final guard. Use --once for a single check (cron-friendly);
without it, loops every CHECK_SEC seconds (default 120).

A restart never repeats the hourly forced buy: the hour is recorded in
work/live_state.json before any order is sent.
"""
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK_DIR = os.environ.get("BOT_WORK_DIR") or os.path.join(REPO_ROOT, "work")
STALE_SEC = int(os.environ.get("WATCHDOG_STALE_SEC", "900"))
CHECK_SEC = int(os.environ.get("WATCHDOG_CHECK_SEC", "120"))


def log(msg):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} watchdog: {msg}", flush=True)


def heartbeat_age_sec():
    path = os.path.join(WORK_DIR, "heartbeat.txt")
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


def bot_alive():
    path = os.path.join(WORK_DIR, "bot.lock")
    try:
        with open(path, encoding="utf-8") as fh:
            pid = int((fh.read() or "0").strip() or 0)
    except (OSError, ValueError):
        return False
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def check_once():
    age = heartbeat_age_sec()
    alive = bot_alive()
    if alive and age is not None and age <= STALE_SEC:
        log(f"ok heartbeat age={age:.0f}s")
        return 0
    if alive:
        # Process exists but heartbeat is stale: do not spawn a rival;
        # the lock would refuse it anyway. Report for a human/coordinator.
        log(f"WARNING bot process alive but heartbeat age={age} "
            f"(stale > {STALE_SEC}s); not spawning a duplicate")
        return 1
    log(f"bot not running (heartbeat age={age}); starting run_bot.py")
    os.makedirs(WORK_DIR, exist_ok=True)
    log_fh = open(os.path.join(WORK_DIR, "watchdog.log"), "a", encoding="utf-8")
    subprocess.Popen(
        [sys.executable, os.path.join(REPO_ROOT, "entry", "run_bot.py")],
        cwd=REPO_ROOT, stdout=log_fh, stderr=subprocess.STDOUT,
        start_new_session=True, env=os.environ.copy(),
    )
    return 0


def main(argv):
    if "--once" in argv:
        return check_once()
    while True:
        try:
            check_once()
        except Exception as exc:
            log(f"check failed: {type(exc).__name__}: {exc}")
        time.sleep(CHECK_SEC)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
