#!/usr/bin/env python3
"""
Boros Watchdog — auto-restarts run_bot.py on crash.

Designed for Railway / Linux deployment. Runs as the main process
(Procfile: python watchdog.py) and supervises the trading bot.

Environment variables:
    INITIAL_CAPITAL  — Starting capital (default: 1000)
    CYCLE_INTERVAL   — Seconds between cycles (default: 300)
    MAX_RESTARTS     — Max crash-restarts before giving up (default: 50)
    RESTART_DELAY    — Seconds to wait between restarts (default: 15)
"""

import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BOT_DIR   = Path(__file__).parent
LOCK_FILE = BOT_DIR / ".bot.lock"

CLEAN_EXIT_CODES = {0}

_stop_requested = False


def _ts() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")


def _signal_handler(sig, frame):
    global _stop_requested
    print(f"\n[Watchdog] [{_ts()}] Stop signal received -- will not restart after current exit")
    _stop_requested = True


signal.signal(signal.SIGINT, _signal_handler)
signal.signal(signal.SIGTERM, _signal_handler)


def _clear_lock():
    if LOCK_FILE.exists():
        try:
            LOCK_FILE.unlink()
            print(f"[Watchdog] Cleared stale lock file")
        except Exception as e:
            print(f"[Watchdog] Could not clear lock: {e}")


def run():
    capital       = os.getenv("INITIAL_CAPITAL", "1000")
    interval      = os.getenv("CYCLE_INTERVAL", "300")
    max_restarts  = int(os.getenv("MAX_RESTARTS", "50"))
    restart_delay = int(os.getenv("RESTART_DELAY", "15"))

    cmd = [
        sys.executable,
        "-u",
        str(BOT_DIR / "run_bot.py"),
    ]

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"]  = "1"
    env.setdefault("INITIAL_CAPITAL", capital)
    env.setdefault("CYCLE_INTERVAL", interval)

    restarts = 0
    print(f"[Watchdog] [{_ts()}] Starting Boros trader (max restarts: {max_restarts})")
    print(f"[Watchdog] Command: {' '.join(cmd)}\n")

    while not _stop_requested:
        start = datetime.utcnow()
        print(f"[Watchdog] [{_ts()}] Launching session (attempt {restarts + 1})")

        try:
            proc = subprocess.run(cmd, cwd=str(BOT_DIR), env=env)
            exit_code = proc.returncode
        except Exception as e:
            print(f"[Watchdog] [{_ts()}] Failed to launch: {e}")
            exit_code = -1

        elapsed_min = (datetime.utcnow() - start).total_seconds() / 60

        if _stop_requested:
            print(f"[Watchdog] [{_ts()}] Exited (code {exit_code}) -- stop requested, shutting down")
            break

        if exit_code in CLEAN_EXIT_CODES:
            print(f"[Watchdog] [{_ts()}] Session completed normally (exit 0) -- done")
            break

        restarts += 1
        print(f"\n[Watchdog] [{_ts()}] Session CRASHED (exit {exit_code}) after {elapsed_min:.1f} min")

        if restarts > max_restarts:
            print(f"[Watchdog] Max restarts ({max_restarts}) exceeded -- giving up")
            sys.exit(1)

        print(f"[Watchdog] Restart {restarts}/{max_restarts} -- clearing lock and waiting {restart_delay}s...")
        _clear_lock()
        time.sleep(restart_delay)

    print(f"[Watchdog] [{_ts()}] Watchdog exiting")


if __name__ == "__main__":
    run()
