#!/usr/bin/env python3
"""Replay stored reconstructions through the sandbox verifier and compare with the checks made on the host.
No model usage: a scripted agent copies each stored output into /work/output.

Run: python tests/replay_all.py <runs folder> [<round> ...]
The runs folder holds <round>/<scene>/<agent-variant>/solver/output (a stored reconstruction), the host's check of
it in <round>/_checks/<scene>-<agent-variant>.json, and the scene's normalised video in _videos/<scene>.mp4. Without
round names, every round folder that has a _checks/ folder is replayed. Outputs without a host check are skipped.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS = Path(sys.argv[1]).resolve()
ROUNDS = sys.argv[2:] or sorted(p.name for p in RUNS.iterdir() if (p / "_checks").is_dir())
JOB = "replay-" + time.strftime("%m%d-%H%M%S")
JDIR = ROOT / "jobs" / JOB
TASKS = JDIR / "_tasks"
PY = sys.executable


def task_for(img):
    d = TASKS / img
    if not d.exists():
        shutil.copytree(ROOT / "tests" / "tasks" / "real-video", d, ignore=shutil.ignore_patterns("input", "input.sha256"))
        (d / "input").mkdir()
        try:
            os.link(RUNS / "_videos" / f"{img}.mp4", d / "input" / "input.mp4")
        except OSError:
            shutil.copyfile(RUNS / "_videos" / f"{img}.mp4", d / "input" / "input.mp4")
        t = json.loads((d / "task.json").read_text())
        t["id"] = f"replay-{img}"
        t["stage"] = []
        t["gpu"] = False
        t["limits"]["disk_mb"] = 6000
        (d / "task.json").write_text(json.dumps(t, indent=1))
    return d


def one(job):
    rnd, img, variant, out = job
    trial = f"{img}-{variant}"
    cfg = {"script": "replay_any.sh", "probes_dir": str(ROOT / "tests" / "probes"), "extra_mounts": [[str(out), "/opt/replay", True]]}
    t0 = time.time()
    subprocess.run([PY, "-m", "r2s", "run", "--task", str(task_for(img)), "--agent", "fake", "--agent-cfg", json.dumps(cfg),
                    "--job", JOB, "--trial", trial, "--gpu", "", "--quiet"], cwd=ROOT, capture_output=True, text=True)
    td = JDIR / trial
    rec = {"round": rnd, "video": img, "variant": variant, "seconds": round(time.time() - t0)}
    try:
        row = json.loads((td / "result.json").read_text())
        v = json.loads((td / "verifier" / "out" / "result.json").read_text())
        m = (row.get("measurements") or [{}])[0]
        host = json.loads((RUNS / rnd / "_checks" / f"{img}-{variant}.json").read_text())
        rec.update(state=row["state"], score=row["score"], files=row["artifacts"]["files"], mb=round(row["artifacts"]["bytes"] / 1e6),
                   verifier_s=row["verifier"].get("seconds"), errors=len(m.get("errors") or []), warnings=len(m.get("warnings") or []),
                   host_errors=len(host.get("errors") or []), host_warnings=len(host.get("warnings") or []),
                   same_errors=(m.get("errors") or []) == (host.get("errors") or [])[:20],
                   same_warnings=(m.get("warnings") or []) == (host.get("warnings") or [])[:20],
                   same_info=v.get("info") == host.get("info"))
        if not rec["same_info"]:
            a, b = v.get("info") or {}, host.get("info") or {}
            rec["info_diff"] = {k: [a.get(k), b.get(k)] for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"
    for sub in ("work", "artifacts", "home", "tmp"):           # the copies are large; keep only the records
        shutil.rmtree(td / sub, ignore_errors=True)
    print(json.dumps(rec), flush=True)
    return rec


jobs, skipped = [], []
for rnd in ROUNDS:
    for out in sorted((RUNS / rnd).glob("*/*/solver/output")):
        scene, variant = out.parts[-4], out.parts[-3]
        missing = [what for what, p in (("host check", RUNS / rnd / "_checks" / f"{scene}-{variant}.json"),
                                        ("video", RUNS / "_videos" / f"{scene}.mp4")) if not p.is_file()]
        if missing:
            skipped.append({"round": rnd, "scene": scene, "variant": variant, "missing": missing})
        else:
            jobs.append((rnd, scene, variant, out))
if skipped:                       # said up front, so a smaller "N of N" is never silent
    print(f"skipped {len(skipped)} outputs: " + "; ".join(f"{s['round']}/{s['scene']}/{s['variant']} (no {', no '.join(s['missing'])})"
                                                        for s in skipped), flush=True)
TASKS.mkdir(parents=True, exist_ok=True)
for j in jobs:
    task_for(j[1])
with ThreadPoolExecutor(3) as ex:
    recs = list(ex.map(one, jobs))
match = sum(1 for r in recs if r.get("same_info") and r.get("same_errors") and r.get("same_warnings"))
(ROOT / "tests" / "results-replay.json").write_text(json.dumps({"job": JOB, "results": recs, "skipped": skipped}, indent=1))
print(f"{match} of {len(recs)} replays give the same checker report in the sandbox as on the host"
      + (f"; {len(skipped)} outputs skipped (listed above)" if skipped else ""))
