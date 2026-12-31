#!/usr/bin/env python3
"""Turn one Harbor trial (a lab's run of an exported task) into an r2s trial folder, so that we can judge it centrally
with `python -m r2s judge` against the private ground truth (decision 5, 2026-12-14). The ground truth stays with us:
the Harbor task never contained it.

  python harbor/to_r2s_trial.py <harbor trial dir> --task <r2s task dir, with gt/> --out <new r2s trial dir>
  python -m r2s judge <new r2s trial dir> --agent codex --model <judge model> --image <pinned judge image> --image-id <id>

Harbor saves the declared artifact /work/output under <harbor trial>/artifacts/work/output. Everything a lab sends is
untrusted: the files are copied with links kept as links, then r2s's own collect step copies regular files only (links
and special files skipped, size capped), exactly as for our own runs. The lab's run record (agent, model, reward) is
kept beside it in harbor_trial.json.

A trial our back ends stopped for disk (StorageLimitExceededError, HostDiskLowError) is marked as such: `r2s judge`
then judges nothing and scores nothing for it. A stop for disk is never the model's failure (Bryan, 2026-12-15): run
the trial again with a larger --override-storage-mb, or once the disk has room.
"""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT / "sandbox"))
from r2s.cli import default_image  # noqa: E402
from r2s.trial import Trial  # noqa: E402
from r2s.weights import check as weight_check  # noqa: E402

DISK_ERRORS = {"StorageLimitExceededError": "disk_limit", "HostDiskLowError": "host_disk_low"}
DISK_NOTES = {"storage-exceeded.txt": "disk_limit", "host-disk-low.txt": "host_disk_low"}


def disk_stop(harbor_trial, result):
    """("disk_limit" | "host_disk_low", why) if our back end stopped this Harbor trial for disk, else None. Looks at the
    error Harbor recorded (the trial's and each step's) and at the note the Apptainer back end leaves."""
    infos = [(result or {}).get("exception_info")]
    infos += [st.get("exception_info") for st in (result or {}).get("step_results") or [] if isinstance(st, dict)]
    for i in infos:
        if isinstance(i, dict) and i.get("exception_type") in DISK_ERRORS:
            return DISK_ERRORS[i["exception_type"]], str(i.get("exception_message", ""))[:300]
    for note, why in DISK_NOTES.items():
        for f in Path(harbor_trial).glob(f"env-*/{note}"):
            if f.is_file() and not f.is_symlink():
                return why, f.read_text(errors="replace")[:300].strip()
    return None


def convert(harbor_trial, task_dir, out, backend="apptainer", image=""):
    h, task_dir, out = Path(harbor_trial).resolve(), Path(task_dir).resolve(), Path(out).resolve()
    src = h / "artifacts" / "work" / "output"
    if not (task_dir / "task.json").exists() or not json.loads((task_dir / "task.json").read_text()).get("judge"):
        raise SystemExit(f"{task_dir} is not an r2s task with a judge section")
    record = {}
    for name in ("result.json", "config.json"):
        try:
            record[name] = json.loads((h / name).read_text())
        except (OSError, ValueError):
            pass
    stop = disk_stop(h, record.get("result.json"))
    if not src.is_dir() and not stop:
        raise SystemExit(f"{src} not found: the Harbor trial has no collected /work/output")
    t = Trial(out, {"trial_id": out.name, "task_dir": str(task_dir), "agent": "fake", "agent_cfg": {},
                    "image": default_image(backend, image), "backend": backend, "gpu": "",
                    "source": {"harbor_trial": str(h)}})
    def special(d, names):                   # FIFOs, sockets, devices: copytree cannot copy them (Docker side, Dec 15)
        return [n for n in names if not (os.path.islink(os.path.join(d, n)) or os.path.isfile(os.path.join(d, n))
                                         or os.path.isdir(os.path.join(d, n)))]
    if src.is_dir():
        shutil.copytree(src, t.dir / "work" / "output", symlinks=True, ignore=special)   # links stay links; collect skips them
    else:                                    # stopped for disk before anything was collected: kept, not scored
        (t.dir / "work" / "output").mkdir(parents=True)
    manifest = t.collect()
    (t.dir / "harbor_trial.json").write_text(json.dumps(record, indent=1, default=str))
    weights = weight_check(h, t.dir / "weights.json")         # what arrived with the trial; our Apptainer back end has also written env-*/weights.json
    if stop:
        t.status["exit_reason"], t.status["runner_failure"] = stop
        t._save_status()
    return {"r2s_trial": str(t.dir), "files": len(manifest.get("files", [])) if isinstance(manifest, dict) else None,
            "skipped": manifest.get("skipped") if isinstance(manifest, dict) else None, "weights": weights,
            **({"stopped_for_disk": stop[0], "not_scored": True} if stop else {})}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("harbor_trial")
    ap.add_argument("--task", required=True, help="the r2s task folder the Harbor task was exported from (with gt/)")
    ap.add_argument("--out", required=True, help="the r2s trial folder to create")
    ap.add_argument("--backend", default="apptainer", choices=["apptainer", "docker"])
    ap.add_argument("--image", default="", help="judge image (default: the back end's default image)")
    a = ap.parse_args()
    print(json.dumps(convert(a.harbor_trial, a.task, a.out, a.backend, a.image)))


if __name__ == "__main__":
    main()
