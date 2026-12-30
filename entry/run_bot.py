#!/usr/bin/env python3
"""Launcher for the dip-bank-crypto-desk live bot.

Sets sane defaults and execs live_bot.py in-process so the lock file,
heartbeat and state all belong to one process. Configuration is via
environment only; no secrets live in this repo:

  PREDICTED_AGENT_FILE  JSON file outside the repo with api_key/handle
  COMMIT8               first 8 chars of the submitted commit (order tag)
  TICK_SEC              tick interval seconds (default 300)
  DRY_RUN=1             log intended orders, send nothing
  ONCE=1                run a single tick and exit
  BOT_WORK_DIR          override work/ (heartbeat, state, log, lock)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import live_bot  # noqa: E402


def main() -> int:
    os.environ.setdefault("TICK_SEC", "300")
    return live_bot.main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
