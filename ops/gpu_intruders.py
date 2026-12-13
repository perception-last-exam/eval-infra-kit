#!/usr/bin/env python3
"""List the running trials of a job whose GPU is being used by someone else as well.

  python3 ops/gpu_intruders.py gemini4neon

Prints one line per such trial ("<trial> GPU <n>") and nothing when every running trial has its GPU to
itself. Runs started with `--gpu auto` watch this themselves (r2s/cli.py, guard_gpu); this is for checking
from outside, and for runs started before that existed.
"""
import os
import json
import sys
from pathlib import Path

# The sandbox folder these runs live in: $R2S_HOME, or ../sandbox next to this folder.
ROOT = Path(os.environ.get("R2S_HOME") or Path(__file__).resolve().parent.parent / "sandbox")
sys.path.insert(0, str(ROOT))
from r2s import cli  # noqa: E402


def main():
    for d in sorted((ROOT / "jobs" / sys.argv[1]).iterdir()):
        try:
            state = json.loads((d / "status.json").read_text()).get("state")
            gpu = str(json.loads((d / "trial.json").read_text()).get("gpu", ""))
        except (OSError, ValueError):
            continue
        if state == "running" and gpu.isdigit() and cli.only_ours(int(gpu)) is False:
            print(f"{d.name} GPU {gpu}")


if __name__ == "__main__":
    main()
