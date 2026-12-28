"""Sandbox entrypoint for predicted-options-all-week-01 (program/v1, Python 3.13).

The grader sandbox runs offline with no secrets; all it needs from this
repository is the bind-by-receipt file. This copies PREDICTED.json from the
repository root (/bot in the sandbox) to /output/PREDICTED.json, byte for
byte. The live trading bot is python/bot.py and runs on the operator's own
infrastructure, never in the sandbox.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def find_source() -> Path:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    candidate = bot_dir / "PREDICTED.json"
    if candidate.exists():
        return candidate
    return Path(__file__).resolve().parent / "PREDICTED.json"


def main() -> int:
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = find_source()
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, output_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"could not copy {src} to {output_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
