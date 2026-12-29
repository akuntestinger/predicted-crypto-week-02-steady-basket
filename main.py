"""Sandbox entrypoint for predicted-crypto-week-02 (program/v1, Python stdlib only).

Copies PREDICTED.json from the repository root (/bot in the sandbox, or beside
this file locally) to /output/PREDICTED.json. Live trading runs outside the
sandbox via bot.py; this entrypoint runs offline with env_secrets: false.

If PREDICTED.json is missing (bind not done yet) this fails clearly with
exit code 1, matching the starter kit behaviour.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    if not src.is_file():
        beside = Path(__file__).resolve().parent / "PREDICTED.json"
        if beside.is_file():
            src = beside
    os.makedirs(output_dir, exist_ok=True)
    dst = output_dir / "PREDICTED.json"
    try:
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {src}: {exc}", file=sys.stderr)
        return 1
    # chmod ONLY the output file, never the output directory.
    os.chmod(dst, 0o644)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
