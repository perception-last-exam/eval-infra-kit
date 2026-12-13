#!/usr/bin/env python3
"""Free the disk space a FINISHED trial no longer needs: downloaded packages and scratch that can be fetched
again. Nothing the solver made is touched: its work folder, sources, frames, outputs, logs and the collected
artifacts all stay.

Removed: tmp/ (the container's /tmp and /dev/shm), home/.cache and home/.local (pip, model downloads), and
any Python virtual environment under work/ that is not inside work/output/.

  python3 ops/recon_prune.py jobs/gemini4neon/IMG_6989-blender        one trial
  python3 ops/recon_prune.py --job gemini4neon                        every finished trial of a job
  add --dry-run to list without deleting

A trial is pruned only when it has a result.json and its agent ended normally (exit reason "ok"), because a
trial that may still be continued needs its environment.
"""
import json
import os
import shutil
import sys
import time
from pathlib import Path

# The sandbox folder these runs live in: $R2S_HOME, or ../sandbox next to this folder.
ROOT = Path(os.environ.get("R2S_HOME") or Path(__file__).resolve().parent.parent / "sandbox")


def size(path):
    total = 0
    for base, dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                total += os.lstat(os.path.join(base, f)).st_size
            except OSError:
                pass
    return total


def targets(trial):
    out = [p for p in (trial / "tmp", trial / "home" / ".cache", trial / "home" / ".local") if p.exists() and not p.is_symlink()]
    work = trial / "work"
    keep = (work / "output").resolve()
    for base, dirs, files in os.walk(work, followlinks=False):
        b = Path(base)
        if b.resolve() == keep:
            dirs[:] = []
            continue
        if "pyvenv.cfg" in files:
            out.append(b)
            dirs[:] = []
    return out


def prune(trial, dry):
    trial = Path(trial).resolve()
    res = trial / "result.json"
    if not res.exists():
        print(f"{trial.name}: no result yet; left alone")
        return 0
    if json.loads(res.read_text()).get("exit_reason") != "ok":
        print(f"{trial.name}: did not end normally; left alone (it may still be continued)")
        return 0
    freed, rows = 0, []
    for t in targets(trial):
        n = size(t)
        rows.append({"path": str(t.relative_to(trial)), "bytes": n})
        freed += n
        if not dry:
            shutil.rmtree(t, ignore_errors=True)
    if not dry:
        (trial / "tmp" / "shm").mkdir(parents=True, exist_ok=True)      # the runner expects these to exist
        with open(trial / "pruned.jsonl", "a") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "removed": rows}) + "\n")
    print(f"{trial.name}: {'would free' if dry else 'freed'} {freed / 1e9:.1f} GB ({', '.join(r['path'] for r in rows) or 'nothing to remove'})")
    return freed


def main():
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry = "--dry-run" in sys.argv
    if args[:1] == ["--job"]:
        trials = sorted(p.parent for p in (ROOT / "jobs" / args[1]).glob("*/result.json"))
    else:
        trials = args
    if not trials:
        sys.exit(__doc__)
    total = sum(prune(t, dry) for t in trials)
    print(f"total: {total / 1e9:.1f} GB")


if __name__ == "__main__":
    main()
