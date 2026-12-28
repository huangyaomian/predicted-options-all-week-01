"""Entrypoint for the predicted-options-all-week-01 submission.

The strategy result is precomputed and stored next to this script (or in
the bot directory provided by the sandbox) as PREDICTED.json. Running
this module simply forwards that file, unchanged, into the output
directory the sandbox expects to collect.
"""

import os
import shutil
import sys
from pathlib import Path

RESULT_NAME = "PREDICTED.json"
DEFAULT_OUTPUT = "/output"


def locate_result() -> Path:
    """Return where the precomputed result file should be read from."""
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR")
    if bot_dir:
        candidate = Path(bot_dir) / RESULT_NAME
        if candidate.is_file():
            return candidate
    return Path(__file__).resolve().parent / RESULT_NAME


def destination_dir() -> Path:
    """Return the directory the result must be delivered into."""
    configured = os.environ.get("MAKEFUN_OUTPUT_DIR")
    return Path(configured) if configured else Path(DEFAULT_OUTPUT)


def deliver() -> int:
    """Copy the result file into place; report failure via exit code."""
    source = locate_result()
    target_dir = destination_dir()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target_dir / RESULT_NAME)
    except OSError as problem:
        print(f"failed to deliver {RESULT_NAME}: {problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(deliver())
