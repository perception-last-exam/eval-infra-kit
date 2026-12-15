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


def convert(harbor_trial, task_dir, out, backend="apptainer", image=""):
    h, task_dir, out = Path(harbor_trial).resolve(), Path(task_dir).resolve(), Path(out).resolve()
    src = h / "artifacts" / "work" / "output"
    if not src.is_dir():
        raise SystemExit(f"{src} not found: the Harbor trial has no collected /work/output")
    if not (task_dir / "task.json").exists() or not json.loads((task_dir / "task.json").read_text()).get("judge"):
        raise SystemExit(f"{task_dir} is not an r2s task with a judge section")
    record = {}
    for name in ("result.json", "config.json"):
        try:
            record[name] = json.loads((h / name).read_text())
        except (OSError, ValueError):
            pass
    t = Trial(out, {"trial_id": out.name, "task_dir": str(task_dir), "agent": "fake", "agent_cfg": {},
                    "image": default_image(backend, image), "backend": backend, "gpu": "",
                    "source": {"harbor_trial": str(h)}})
    def special(d, names):                   # FIFOs, sockets, devices: copytree cannot copy them (Docker side, Dec 15)
        return [n for n in names if not (os.path.islink(os.path.join(d, n)) or os.path.isfile(os.path.join(d, n))
                                         or os.path.isdir(os.path.join(d, n)))]
    shutil.copytree(src, t.dir / "work" / "output", symlinks=True, ignore=special)   # links stay links; collect skips them
    manifest = t.collect()
    (t.dir / "harbor_trial.json").write_text(json.dumps(record, indent=1, default=str))
    return {"r2s_trial": str(t.dir), "files": len(manifest.get("files", [])) if isinstance(manifest, dict) else None,
            "skipped": manifest.get("skipped") if isinstance(manifest, dict) else None}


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
