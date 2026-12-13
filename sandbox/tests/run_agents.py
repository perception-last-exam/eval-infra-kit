#!/usr/bin/env python3
"""End-to-end tests with a real agent CLI inside the sandbox (uses a little model quota).

Run: python tests/run_agents.py --agent codex --model gpt-6-luna [--effort low] [--auth subscription] [test ...]
Tests: single, abort_resume, crash_resume, parallel
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from r2s.backends import pids_with_tag as _pids_with_tag  # noqa: E402
from r2s.trial import trial_tag  # noqa: E402

PY = sys.executable
ap = argparse.ArgumentParser()
ap.add_argument("--agent", required=True)
ap.add_argument("--model", required=True)
ap.add_argument("--effort", default="low")
ap.add_argument("--auth", default="subscription")
ap.add_argument("--task", default="tests/tasks/smoke-table")
ap.add_argument("--agent-cfg", default="", help="JSON passed through to the agent settings, e.g. a workspace_id")
ap.add_argument("tests", nargs="*")
A = ap.parse_args()
JOB = f"agents-{A.agent}-" + time.strftime("%m%d-%H%M%S")


def start(trial, wait=True):
    argv = [PY, "-m", "r2s", "run", "--task", A.task, "--agent", A.agent, "--model", A.model, "--effort", A.effort,
            "--auth", A.auth, "--job", JOB, "--trial", trial, "--gpu", "auto", "--quiet", "--cfg", json.dumps({"watch_interval_s": 3})]
    if A.agent_cfg:
        argv += ["--agent-cfg", A.agent_cfg]
    if wait:
        return subprocess.run(argv, cwd=ROOT, capture_output=True, text=True)
    return subprocess.Popen(argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)


def tdir(t):
    return ROOT / "jobs" / JOB / t


def pids_with_tag(trial):
    return _pids_with_tag(trial_tag(tdir(trial)))


def row(t):
    p = tdir(t) / "result.json"
    return json.loads(p.read_text()) if p.exists() else None


def brief(r):
    if not r:
        return None
    return {"state": r["state"], "score": r["score"], "exit": r["exit_reason"], "attempts": [a["status"] for a in r["attempts"]],
            "sessions": sorted({a.get("session") for a in r["attempts"] if a.get("session")}), "active_s": r["active_s"],
            "gpu": r["gpu"], "creds_left": r["credentials_left"], "secrets": r["secrets_in_logs"], "auth_note": r["auth_note"],
            "tokens_out": r["usage"].get("output_tokens"), "denied_hosts": len(r["network"]["denied"])}


def working(t, timeout=180):
    """Wait until the agent has started doing things (its log has grown past the first events)."""
    log = tdir(t) / "logs" / "agent-1.jsonl"
    t0 = time.time()
    while time.time() - t0 < timeout:
        if log.exists() and log.stat().st_size > 1500:
            return True
        time.sleep(1)
    return False


def t_single():
    start("single")
    r = row("single")
    ok = r and r["state"] == "scored" and r["exit_reason"] == "ok" and not r["credentials_left"] and r["secrets_in_logs"] == 0
    return ok, brief(r)


def _interrupt(trial, sig):
    p = start(trial, wait=False)
    began = working(trial)
    time.sleep(4)
    os.kill(p.pid, sig)
    p.wait(timeout=90)
    time.sleep(1)
    left = len(pids_with_tag(trial))
    r2 = subprocess.run([PY, "-m", "r2s", "resume", str(tdir(trial))], cwd=ROOT, capture_output=True, text=True)
    r = row(trial)
    return began, left, r, r2


def t_abort_resume():
    began, left, r, r2 = _interrupt("abort", signal.SIGTERM)
    b = brief(r)
    ok = began and left == 0 and r and b["attempts"][0] == "aborted" and b["attempts"][-1] == "ok" and len(b["sessions"]) == 1 and r["state"] == "scored" and not r["credentials_left"]
    return ok, {"agent_was_working": began, "leftover_after_abort": left, **(b or {"resume_out": r2.stdout[-300:] + r2.stderr[-300:]})}


def t_crash_resume():
    began, left, r, r2 = _interrupt("crash", signal.SIGKILL)
    b = brief(r)
    ok = began and left > 0 and r and b["attempts"][0] == "runner_died" and b["attempts"][-1] == "ok" and len(b["sessions"]) == 1 and r["state"] == "scored" and not pids_with_tag("crash") and not r["credentials_left"]
    return ok, {"agent_was_working": began, "container_alive_after_crash": left > 0, "leftover_after_resume": len(pids_with_tag("crash")), **(b or {"resume_out": r2.stdout[-300:] + r2.stderr[-300:]})}


def t_parallel():
    ps = [start(f"par{i}", wait=False) for i in range(3)]
    for p in ps:
        p.wait(timeout=2400)
    rows = [row(f"par{i}") for i in range(3)]
    ok = all(r and r["state"] == "scored" and r["exit_reason"] == "ok" and not r["credentials_left"] for r in rows) and len({r["gpu"] for r in rows if r}) == 3
    return ok, [brief(r) for r in rows]


TESTS = {"single": t_single, "abort_resume": t_abort_resume, "crash_resume": t_crash_resume, "parallel": t_parallel}
results = []
for name in (A.tests or list(TESTS)):
    t0 = time.time()
    try:
        ok, info = TESTS[name]()
    except Exception as e:
        ok, info = False, {"error": f"{type(e).__name__}: {e}"}
    results.append({"test": name, "ok": bool(ok), "seconds": round(time.time() - t0), "info": info})
    print("PASS" if ok else "FAIL", name, f"({time.time() - t0:.0f} s)", json.dumps(info, default=str)[:900], flush=True)
BACKEND = os.environ.get("R2S_BACKEND", "apptainer")
out = ROOT / "tests" / (f"results-agents-{A.agent}.json" if BACKEND == "apptainer" else f"results-agents-{A.agent}-{BACKEND}.json")
out.write_text(json.dumps({"job": JOB, "agent": A.agent, "model": A.model, "effort": A.effort, "auth": A.auth, "results": results}, indent=1, default=str))
print(f"{sum(r['ok'] for r in results)} of {len(results)} passed; jobs/{JOB}; {out}")
