"""Command line: python -m r2s run|resume|verify|show ..."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .trial import ROOT, Trial


def pick_gpu(jobs_dir):
    """Least-used GPU that no other trial of this job tree holds. Returns "" when there is none."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=index,memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    locks = Path(jobs_dir) / ".gpu-locks"
    locks.mkdir(parents=True, exist_ok=True)
    cands = sorted((int(m), int(i)) for i, m in (line.split(",") for line in out.strip().splitlines()))
    max_used = int(os.environ.get("R2S_GPU_MAX_USED_MB", "2000"))    # raise on a shared machine whose GPUs are never idle
    for used, idx in cands:
        if used > max_used:
            continue
        lock = locks / f"{idx}.lock"
        try:
            holder = int(lock.read_text())
            os.kill(holder, 0)
            continue                      # held by a live runner
        except (OSError, ValueError):
            pass
        try:
            fd = os.open(lock, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return str(idx)
        except OSError:
            continue
    return ""


def cmd_run(a):
    task_dir = Path(a.task).resolve()
    jobs = Path(a.jobs).resolve()
    trial_id = a.trial or f"{task_dir.name}__{a.agent}__{time.strftime('%m%d-%H%M%S')}-{os.getpid() % 10000}"
    if a.backend == "docker":
        image = a.image or os.environ.get("R2S_IMAGE", "r2s-base:0.1")
    else:
        image = a.image or os.environ.get("R2S_IMAGE") or str(ROOT / "image" / ("r2s-base.dir" if (ROOT / "image" / "r2s-base.dir").is_dir() else "r2s-base.sif"))
    agent_cfg = {"model": a.model, "effort": a.effort, "auth": a.auth}
    agent_cfg.update(json.loads(a.agent_cfg) if a.agent_cfg else {})
    gpu = a.gpu
    if gpu == "auto":
        needs = json.loads((task_dir / "task.json").read_text()).get("gpu")
        gpu, t0 = pick_gpu(jobs), time.time()
        while needs and gpu == "" and time.time() - t0 < a.gpu_wait:     # wait for a free GPU rather than run without one
            time.sleep(10)
            gpu = pick_gpu(jobs)
        if needs and gpu == "":
            sys.exit(f"no free GPU after {a.gpu_wait} s; pass --gpu N to choose one")
    cfg = {"trial_id": trial_id, "task_dir": str(task_dir), "agent": a.agent, "agent_cfg": agent_cfg, "image": image,
           "backend": a.backend, "gpu": gpu, "quiet": a.quiet}
    cfg.update(json.loads(a.cfg) if a.cfg else {})
    t = Trial(jobs / a.job / trial_id, cfg)
    row = t.run()
    _report(row, t)


def cmd_resume(a):
    t = Trial(a.trial_dir)
    row = t.run(resume=True)
    _report(row, t)


def cmd_verify(a):
    """Collect and score again without running the agent (after a verifier change)."""
    t = Trial(a.trial_dir)
    manifest = t.collect()
    verdict = t.verify()
    row = t.finish(manifest, verdict)
    _report(row, t)


def _report(row, t):
    if row is None:
        print(json.dumps({"trial": t.name, "state": "interrupted", "dir": str(t.dir)}))
        sys.exit(3)
    keep = ("trial", "task", "agent", "model", "state", "score", "all_pass", "exit_reason", "active_s")
    print(json.dumps({k: row.get(k) for k in keep} | {"dir": str(t.dir)}))


def main():
    ap = argparse.ArgumentParser(prog="r2s")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run one trial: agent, collect, verify")
    r.add_argument("--task", required=True)
    r.add_argument("--agent", required=True, choices=["codex", "claude-code", "fake"])
    r.add_argument("--model", default="")
    r.add_argument("--effort", default="low")
    r.add_argument("--auth", default="subscription", choices=["subscription", "api-key"])
    r.add_argument("--agent-cfg", default="", help="JSON merged into the agent settings")
    r.add_argument("--cfg", default="", help="JSON merged into the trial settings (limits, watch_interval_s, ...)")
    r.add_argument("--job", default="adhoc")
    r.add_argument("--jobs", default=str(ROOT / "jobs"))
    r.add_argument("--trial", default="")
    r.add_argument("--image", default="")
    r.add_argument("--backend", default=os.environ.get("R2S_BACKEND", "apptainer"), choices=["apptainer", "docker"])
    r.add_argument("--gpu", default="auto", help="GPU index, 'auto' or '' for none")
    r.add_argument("--gpu-wait", type=int, default=900, help="seconds to wait for a free GPU with --gpu auto")
    r.add_argument("--quiet", action="store_true")
    r.set_defaults(fn=cmd_run)
    s = sub.add_parser("resume", help="continue an interrupted trial in the same session")
    s.add_argument("trial_dir")
    s.set_defaults(fn=cmd_resume)
    v = sub.add_parser("verify", help="collect and score an existing trial again")
    v.add_argument("trial_dir")
    v.set_defaults(fn=cmd_verify)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
