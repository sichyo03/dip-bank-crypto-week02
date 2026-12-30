#!/usr/bin/env python3
"""Sandbox entrypoint for make.fun predicted-crypto-week-02.

Copies the bind receipt PREDICTED.json byte-identically from the bot
directory to the output directory. No trading happens in the sandbox;
the live bot lives in entry/live_bot.py and runs outside it.
"""
import os
import shutil
import sys


def main() -> int:
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "/bot")
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    src = os.path.join(bot_dir, "PREDICTED.json")
    dst = os.path.join(output_dir, "PREDICTED.json")
    os.makedirs(output_dir, exist_ok=True)
    # Byte-identical copy: no parsing, no reformatting.
    shutil.copyfile(src, dst)
    print(f"copied {src} -> {dst} ({os.path.getsize(dst)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
