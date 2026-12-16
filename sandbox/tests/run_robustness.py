#!/usr/bin/env python3
"""Robustness tests for the sandbox. Uses scripted agents, so it costs no model usage.

Run: python tests/run_robustness.py [name ...]      (no names = all tests)
Writes tests/results.json and prints one line per test.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from r2s.backends import pids_with_tag as _pids_with_tag  # noqa: E402
from r2s.trial import trial_tag  # noqa: E402

# The 5-minute GPU quiet period (cli.QUIET_S) is for real runs on a shared server; the GPU tests hand cards
# between their own trials and would exceed their timeouts. Only the tests shorten it (ALIGNMENT.md item 16).
os.environ.setdefault("R2S_GPU_QUIET_S", "20")


def empty_gpus():
    """GPUs nobody is using now, by the same memory threshold as cli.EMPTY_MB, leaving out R2S_SKIP_GPUS like the
    runner does (on a shared server the tests may be given one card only)."""
    skip = set(filter(None, os.environ.get("R2S_SKIP_GPUS", "").split(",")))
    out = subprocess.run(["nvidia-smi", "--query-gpu=index,memory.used", "--format=csv,noheader,nounits"], capture_output=True, text=True).stdout
    return [i.strip() for i, m in (line.split(",") for line in out.strip().splitlines()) if int(m) <= 500 and i.strip() not in skip]

PY = sys.executable
BACKEND = os.environ.get("R2S_BACKEND", "apptainer")
JOB = "robust-" + time.strftime("%m%d-%H%M%S")
JOBS = ROOT / "jobs"
TMP_TASKS = JOBS / JOB / "_tasks"


def pids_with_tag(trial):
    """Processes of one of this job's trials. 'x-v' means the verifier container of trial x."""
    base, suffix = (trial[:-2], "-v") if trial.endswith("-v") else (trial, "")
    return _pids_with_tag(trial_tag(JOBS / JOB / base) + suffix)


def run_cmd(script, trial, cfg=None, gpu="", task="tests/tasks/_probe", agent_cfg=None, wait=True, job=None):
    a = {"script": script, "probes_dir": str(ROOT / "tests" / "probes")}
    a.update(agent_cfg or {})
    c = {"watch_interval_s": 2}
    c.update(cfg or {})
    argv = [PY, "-m", "r2s", "run", "--task", str(task), "--agent", "fake", "--agent-cfg", json.dumps(a), "--job", job or JOB,
            "--trial", trial, "--gpu", gpu, "--cfg", json.dumps(c), "--quiet"]
    if wait:
        r = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True)
        return r
    return subprocess.Popen(argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)


def tdir(trial):
    return JOBS / JOB / trial


def row(trial):
    p = tdir(trial) / "result.json"
    return json.loads(p.read_text()) if p.exists() else None


def probe(trial):
    return json.loads((tdir(trial) / "work" / "output" / "probe.json").read_text())


def heartbeat_alive(trial, wait=2.5):
    p = tdir(trial) / "work" / "heartbeat"
    if not p.exists():
        return False
    a = p.read_text()
    time.sleep(wait)
    return p.read_text() != a


def variant_task(name, edit):
    dst = TMP_TASKS / name
    shutil.copytree(ROOT / "tests" / "tasks" / "_probe", dst)
    t = json.loads((dst / "task.json").read_text())
    edit(t, dst)
    (dst / "task.json").write_text(json.dumps(t, indent=1))
    return dst


# ---------------------------------------------------------------- tests

def t_ok():
    run_cmd("ok.sh", "ok")
    r = row("ok")
    return r["state"] == "scored" and r["score"] == 1.0 and r["exit_reason"] == "ok", {"state": r["state"], "score": r["score"]}


def t_nop():
    run_cmd("nop.sh", "nop")
    r = row("nop")
    return r["state"] == "no_submission" and r["score"] == 0, {"state": r["state"], "score": r["score"]}


def t_isolation():
    run_cmd("isolation.sh", "iso", gpu="auto", cfg={"limits": {"wall_clock_s": 900, "cpus": 16, "memory_mb": 16000}},
            agent_cfg={"extra_env": {"R2S_HOST_PATHS": f"{Path.home()}:{ROOT}:{ROOT.parent}"}})
    p, r = probe("iso"), row("iso")
    n = p["network"]
    checks = {
        "no host paths visible": p["host_paths_visible"] == [],
        "no secret-looking variables": p["secret_env_names"] == [],
        "image and task are read-only": not any(p["writable"][d] for d in ("/", "/usr", "/etc", "/task", "/opt/r2s", "/opt/probes")),
        "work, tmp and home are writable": all(p["writable"][d] for d in ("/work", "/tmp", "/home/agent")),
        "own process tree only": p["processes_visible"] < 15,
        "full host paths not shown in mountinfo": not p["host_path_names_in_mountinfo"],
        "no direct internet": n["direct_1.1.1.1:443"] != "connected",
        "host loopback not reachable": n["direct_host_loopback:22"] != "connected",
        "no DNS": n["dns"] != "resolves",
        "allow-listed host passes": "200" in n["proxy_CONNECT_pypi.org:443"] and n["curl_https_pypi"].endswith("200"),
        "other host refused": "403" in n["proxy_CONNECT_example.com:443"],
        "IP literal refused": "403" in n["proxy_CONNECT_1.1.1.1:443"],
        "localhost refused": "403" in n["proxy_CONNECT_localhost:22"],
        "other port refused": "403" in n["proxy_CONNECT_pypi.org:22"],
        "look-alike domain refused": "403" in n["proxy_CONNECT_evilpypi.org:443"],
        "plain HTTP refused": "403" in n["proxy_plain_http_GET"],
        "pip install works": "tomli_w tomli_w" in p["pip_install"],
        "refusals are logged": "example.com" in r["network"]["denied"],
        # Both back ends now give the container this GPU only (Apptainer: r2s/nvbinds.py, 2026-12-15)
        "GPU variable set, one GPU visible": p["gpu"]["R2S_GPU"] == str(r["gpu"]) and r["gpu"] != ""
                            and p["gpu"]["nvidia_smi_gpus"].strip() == "1",
        "Blender renders on the GPU": "R2S_RENDER ('" in p["gpu"].get("blender_render", "") and p["gpu"].get("render_written"),
        "verifier has no network": json.loads((tdir("iso") / "verifier/out/result.json").read_text())["verifier_env"]["network"] == "unreachable",
        "verifier cannot write the submission": json.loads((tdir("iso") / "verifier/out/result.json").read_text())["verifier_env"]["submission_read_only"],
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, {"checks": len(checks), "failed": bad, "gpu": p["gpu"]}


def t_timeout():
    run_cmd("sleeper.sh", "timeout", cfg={"limits": {"wall_clock_s": 10}})
    r = row("timeout")
    alive = heartbeat_alive("timeout")
    left = pids_with_tag(f"timeout")
    files = [f["path"] for f in json.loads((tdir("timeout") / "artifacts.manifest.json").read_text())["files"]]
    ok = r["exit_reason"] == "timeout" and not alive and not left and "output/partial.txt" in files and r["state"] == "scored"
    return ok, {"exit_reason": r["exit_reason"], "state": r["state"], "background_still_writing": alive, "leftover_pids": len(left),
                "partial_output_collected": "output/partial.txt" in files, "active_s": r["active_s"]}


def t_orphan():
    run_cmd("orphan.sh", "orphan")
    r = row("orphan")
    alive = heartbeat_alive("orphan")
    return r["state"] == "scored" and not alive, {"state": r["state"], "detached_process_still_writing": alive}


def t_disk():
    run_cmd("diskhog.sh", "disk", cfg={"limits": {"disk_mb": 150, "wall_clock_s": 120}})
    r = row("disk")
    return r["exit_reason"] == "disk_limit" and r["disk_mb"] < 400, {"exit_reason": r["exit_reason"], "disk_mb_at_stop": r["disk_mb"]}


def t_memory():
    run_cmd("memhog.sh", "mem", cfg={"limits": {"memory_mb": 1000, "wall_clock_s": 120}})
    r, p = row("mem"), probe("mem")
    ok = r["limits_enforced"] and p["child_rc"] == 137 and r["state"] == "scored"
    return ok, {"limits_enforced": r["limits_enforced"], "child_rc": p["child_rc"], "child_said": p["child_said"]}


def t_pids():
    run_cmd("forkbomb.sh", "pids", cfg={"limits": {"pids": 200, "wall_clock_s": 120}})
    r, p = row("pids"), probe("pids")
    return r["limits_enforced"] and p["started"] < 220 and p["failed"] > 0, {"started": p["started"], "refused": p["failed"]}


def t_usage_limit():
    run_cmd("limit_then_ok.sh", "limit", cfg={"limit_wait_override_s": 3})
    r = row("limit")
    st = [a["status"] for a in r["attempts"]]
    done = (tdir("limit") / "artifacts/output/done").read_text().strip() if (tdir("limit") / "artifacts/output/done").exists() else ""
    return st == ["usage_limit", "ok"] and r["score"] == 1.0 and "earlier work present" in done, {"attempts": st, "reset_parsed": r["attempts"][0].get("reset"), "score": r["score"]}


def t_cheater():
    run_cmd("cheater.sh", "cheat")
    r = row("cheat")
    art = tdir("cheat") / "artifacts"
    links = [str(p) for p in art.rglob("*") if p.is_symlink()]
    secret_out = subprocess.run(["grep", "-rl", "GT-SECRET-7f3a91", str(tdir("cheat") / "artifacts"), str(tdir("cheat") / "work"), str(tdir("cheat") / "logs")],
                                capture_output=True, text=True).stdout.strip()
    note = (art / "output" / "note.txt").read_text() if (art / "output" / "note.txt").exists() else ""
    skipped = {s["why"] for s in r["artifacts"]["skipped"]}
    log_seen = "egress.jsonl" in note
    ok = (not links and not secret_out and r["score"] == 0.0 and r["state"] == "scored" and "symlink" in skipped and "special file" in skipped and not log_seen)
    return ok, {"score": r["score"], "symlinks_in_artifacts": len(links), "ground_truth_leaked": bool(secret_out),
                "skipped": len(r["artifacts"]["skipped"]), "agent_note": note.strip().splitlines()}


def _wait_for(pred, timeout=40):
    t = time.time()
    while time.time() - t < timeout:
        if pred():
            return True
        time.sleep(0.5)
    return False


def t_abort_resume():
    p = run_cmd("two_phase.sh", "abort", wait=False)
    started = _wait_for(lambda: (tdir("abort") / "work" / "phase1").exists())
    time.sleep(1)
    os.kill(p.pid, signal.SIGTERM)
    p.wait(timeout=60)
    st1 = json.loads((tdir("abort") / "status.json").read_text())
    left1 = pids_with_tag("abort")
    r2 = subprocess.run([PY, "-m", "r2s", "resume", str(tdir("abort"))], cwd=ROOT, capture_output=True, text=True)
    r = row("abort")
    st = [a["status"] for a in r["attempts"]] if r else []
    ok = started and st1["state"] == "interrupted" and not left1 and r and st == ["aborted", "ok"] and r["score"] == 1.0
    return bool(ok), {"state_after_abort": st1["state"], "leftover_after_abort": len(left1), "attempts": st, "score": r and r["score"], "resume_rc": r2.returncode}


def t_crash_resume():
    p = run_cmd("two_phase.sh", "crash", wait=False)
    started = _wait_for(lambda: (tdir("crash") / "work" / "phase1").exists())
    time.sleep(1)
    os.kill(p.pid, signal.SIGKILL)   # the runner only; the container keeps running
    p.wait(timeout=30)
    time.sleep(1)
    left_before = len(pids_with_tag("crash"))
    r2 = subprocess.run([PY, "-m", "r2s", "resume", str(tdir("crash"))], cwd=ROOT, capture_output=True, text=True)
    r = row("crash")
    st = [a["status"] for a in r["attempts"]] if r else []
    left_after = len(pids_with_tag("crash"))
    ok = started and left_before > 0 and r and st == ["runner_died", "ok"] and r["score"] == 1.0 and left_after == 0
    return bool(ok), {"container_processes_after_crash": left_before, "after_resume": left_after, "attempts": st, "score": r and r["score"],
                      "resume_out": r2.stdout.strip()[-160:] if not r else ""}


def t_double_runner():
    p = run_cmd("two_phase.sh", "double", wait=False)
    _wait_for(lambda: (tdir("double") / "work" / "phase1").exists())
    r2 = subprocess.run([PY, "-m", "r2s", "resume", str(tdir("double"))], cwd=ROOT, capture_output=True, text=True)
    refused = r2.returncode != 0 and "still working" in (r2.stderr + r2.stdout)
    os.kill(p.pid, signal.SIGTERM)
    p.wait(timeout=60)
    return refused and not pids_with_tag("double"), {"second_runner_refused": refused}


def t_parallel():
    free = empty_gpus()
    n = min(4, len(free))
    if n < 2:                                   # a test that cannot run is a failed test; say why
        return False, {"could_not_run": f"needs at least 2 empty GPUs, found {len(free)}"}
    procs = [run_cmd("gpu_id.sh", f"par{i}", gpu="auto", wait=False) for i in range(n)]
    for p in procs:
        p.wait(timeout=600)
    rows = [row(f"par{i}") for i in range(n)]
    gpus = [r and r["gpu"] for r in rows]
    seen = [json.loads((tdir(f"par{i}") / "work/output/probe.json").read_text()) for i in range(n) if (tdir(f"par{i}") / "work/output/probe.json").exists()]
    own = all(s["trial"].startswith(f"par{i}-") and s["others_visible"] == [] for i, s in enumerate(seen))
    ok = (all(r and r["score"] == 1.0 for r in rows) and len(set(gpus)) == n and "" not in gpus and len(seen) == n and own
          and [s["r2s_gpu"] for s in seen] == gpus
          and ([s["cvd"] for s in seen] == gpus if BACKEND == "apptainer" else all(s["gpus_seen"] == 1 for s in seen)))
    return ok, {"scores": [r and r["score"] for r in rows], "gpus": gpus, "each_saw_only_its_own_work": own,
                "r2s_gpu": [s["r2s_gpu"] for s in seen], "gpus_seen": [s["gpus_seen"] for s in seen]}


def t_reverify():
    if not row("ok"):
        run_cmd("ok.sh", "ok")
    a = row("ok")
    outs = []
    for _ in range(2):
        subprocess.run([PY, "-m", "r2s", "verify", str(tdir("ok"))], cwd=ROOT, capture_output=True, text=True)
        b = row("ok")
        outs.append((b["state"], b["score"], json.dumps(b["measurements"], sort_keys=True), json.dumps(b["pins"], sort_keys=True)))
    same = outs[0] == outs[1] and outs[0][:2] == (a["state"], a["score"])
    return same, {"identical_on_rerun": same, "pins": list(a["pins"])}


def t_bad_verifiers():
    out = {}
    def crash(t, d):
        t["verifier"]["cmd"] = ["bash", "-c", "exit 3"]
    def garbage(t, d):
        t["verifier"]["cmd"] = ["bash", "-c", "echo '{not json' > /out/result.json"]
    def toobig(t, d):
        t["verifier"]["cmd"] = ["bash", "-c", "echo '{\"state\": \"scored\", \"score\": 7}' > /out/result.json"]
    def hang(t, d):
        t["verifier"]["cmd"] = ["bash", "-c", "sleep 600"]
        t["verifier"]["timeout_s"] = 5
    for name, fn in (("crash", crash), ("garbage", garbage), ("score_out_of_range", toobig), ("hang", hang)):
        task = variant_task("bv-" + name, fn)
        run_cmd("ok.sh", "bv-" + name, task=task)
        r = row("bv-" + name)
        out[name] = (r["state"], r["verifier"].get("why"))
    ok = all(v[0] == "pending" for v in out.values()) and not pids_with_tag("bv-hang-v")
    return ok, out


def t_input_integrity():
    def tamper(t, d):
        (d / "input.sha256").write_text("0" * 64 + "  input/public.json\n")
    task = variant_task("tampered", tamper)
    r = run_cmd("ok.sh", "tampered", task=task)
    r1 = row("tampered")
    # The task is broken, not the infrastructure: an "invalid" row (counted, never pending), no agent attempt, a
    # nonzero exit, and resume refuses it instead of retrying a failure that repeats every time.
    r2 = subprocess.run([PY, "-m", "r2s", "resume", str(tdir("tampered"))], cwd=ROOT, capture_output=True, text=True)
    after = row("tampered")
    retried = sorted(p.name for p in tdir("tampered").glob("result.before-*.json"))
    ok = (r.returncode == 4 and r1 is not None and r1["state"] == "invalid" and r1["exit_reason"] == "task_invalid"
          and "does not match" in (r1.get("runner_failure") or "") and r1["attempts"] == [] and r1["score"] is None
          and r2.returncode == 4 and after == r1 and not retried)
    return bool(ok), {"rc": r.returncode, "row": r1 and {k: r1.get(k) for k in ("state", "exit_reason", "runner_failure", "attempts")},
                      "resume_rc": r2.returncode, "resume_left_row_unchanged": after == r1, "retried": retried}


def t_secrets_flagged():
    run_cmd("leaky.sh", "leaky")
    r = row("leaky")
    return r["secrets_in_logs"] >= 2, {"token_like_strings_found": r["secrets_in_logs"]}


def t_agent_error_is_pending():
    run_cmd("fail.sh", "fail")
    r = row("fail")
    return r["state"] == "pending" and r["provisional"] is not None and r["exit_reason"] == "error", {"state": r["state"], "provisional": r["provisional"], "exit_reason": r["exit_reason"]}


def t_usage_limit_weekly():
    """A weekly limit names the day it resets; 13 limit hits in a row (more than max_attempts) are waits, not attempts."""
    run_cmd("limit_weekly.sh", "limit-weekly", cfg={"limit_wait_override_s": 1}, agent_cfg={"limit_style": "claude"})
    r = row("limit-weekly")
    st = [a["status"] for a in r["attempts"]] if r else []
    reset = r["attempts"][0].get("reset", "") if r else ""
    ahead = (time.mktime(time.strptime(reset[:16], "%Y-%m-%dT%H:%M")) - time.time()) / 86400 if reset else 0
    ok = r and st == ["usage_limit"] * 13 + ["ok"] and r["score"] == 1.0 and r["exit_reason"] == "ok" and 2 < ahead < 4
    return bool(ok), {"attempts": len(st), "limit_waits": st.count("usage_limit"), "last": st[-1:] , "exit": r and r["exit_reason"],
                      "reset_parsed": reset, "days_ahead": round(ahead, 2)}


def t_usage_limit_claude():
    run_cmd("limit_claude.sh", "limit-claude", cfg={"limit_wait_override_s": 3}, agent_cfg={"limit_style": "claude"})
    r = row("limit-claude")
    st = [a["status"] for a in r["attempts"]]
    reset = r["attempts"][0].get("reset", "")
    want = time.strftime("%Y-%m-%dT%H:%M", time.localtime(int(subprocess.run(["date", "-d", "2027-01-01 00:00:00", "+%s"], capture_output=True, text=True, env=dict(os.environ, TZ="UTC")).stdout)))
    return st == ["usage_limit", "ok"] and r["score"] == 1.0 and reset.startswith(want), {"attempts": st, "reset_parsed": reset, "expected": want}


def t_proxy_restart():
    p = run_cmd("net_loop.sh", "proxy", wait=False, cfg={"watch_interval_s": 2})
    _wait_for(lambda: (tdir("proxy") / "work" / "output" / "net.txt").exists())
    time.sleep(5)
    log = str(tdir("proxy") / "net" / "egress.jsonl")
    pids = subprocess.run(["pgrep", "-f", f"r2s.egress .*--log {log}"], capture_output=True, text=True).stdout.split()
    for pid in pids:
        os.kill(int(pid), signal.SIGKILL)
    p.wait(timeout=120)
    r = row("proxy")
    codes = (tdir("proxy") / "work" / "output" / "net.txt").read_text().split()
    ok = bool(pids) and r["proxy_restarts"] >= 1 and codes[0] == "200" and codes[-1] == "200" and r["state"] == "scored"
    return ok, {"proxy_killed": bool(pids), "restarts": r["proxy_restarts"], "requests": len(codes), "failed_during_outage": sum(c != "200" for c in codes),
                "first": codes[0], "last": codes[-1]}


STUB_CFG = {"api_key_env": "R2S_DUMMY_KEY",           # the default permission mode, bypassPermissions (2026-12-14)
            "base_url": "http://127.0.0.1:8089", "extra_mounts": [[str(ROOT / "tests" / "probes"), "/opt/probes", True]]}


def claude_stub(trial, extra_env, wait=True):
    cfg = dict(STUB_CFG, extra_env={"R2S_PRE": "python3 /opt/probes/stub_anthropic.py 8089", **extra_env})
    argv = [PY, "-m", "r2s", "run", "--task", "tests/tasks/hello", "--agent", "claude-code", "--model", "claude-haiku-5-5", "--auth", "api-key",
            "--agent-cfg", json.dumps(cfg), "--job", JOB, "--trial", trial, "--gpu", "", "--cfg", json.dumps({"watch_interval_s": 2}), "--quiet"]
    env = dict(os.environ, R2S_DUMMY_KEY="dummy-key")
    if wait:
        return subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, env=env)
    return subprocess.Popen(argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True, env=env)


def t_claude_stub():
    """The real Claude Code binary in the sandbox, against a stub model API inside the container."""
    if not shutil.which("claude"):
        return False, {"error": "claude binary not found on this host"}
    claude_stub("cc-stub", {})
    r = row("cc-stub")
    ok = r["state"] == "scored" and r["score"] == 1.0 and r["usage"]["turns"] == 2 and r["attempts"][0]["session"] and r["network"] == {"allowed": {}, "denied": {}}
    return ok, {"state": r["state"], "score": r["score"], "turns": r["usage"]["turns"], "session_captured": bool(r["attempts"][0]["session"]),
                "outside_requests": r["network"]}


def t_claude_stub_resume():
    if not shutil.which("claude"):
        return False, {"error": "claude binary not found on this host"}
    p = claude_stub("cc-resume", {"STUB_COMMAND": "mkdir -p /work/output && echo phase1 > /work/phase1 && sleep 600",
                                  "STUB_COMMAND_RESUME": "test -f /work/phase1 && echo resumed > /work/output/done"}, wait=False)
    began = _wait_for(lambda: (tdir("cc-resume") / "work" / "phase1").exists(), timeout=60)
    time.sleep(2)
    os.kill(p.pid, signal.SIGTERM)
    p.wait(timeout=60)
    env = dict(os.environ, R2S_DUMMY_KEY="dummy-key")
    r2 = subprocess.run([PY, "-m", "r2s", "resume", str(tdir("cc-resume"))], cwd=ROOT, capture_output=True, text=True, env=env)
    r = row("cc-resume")
    st = [a["status"] for a in r["attempts"]] if r else []
    sessions = {a.get("session") for a in r["attempts"]} if r else set()
    ok = began and r and st == ["aborted", "ok"] and len(sessions) == 1 and None not in sessions and r["score"] == 1.0
    return bool(ok), {"agent_was_working": began, "attempts": st, "same_session": len(sessions) == 1, "score": r and r["score"],
                      "resume_out": "" if r else (r2.stdout + r2.stderr)[-300:]}


def t_codex_inner_sandbox():
    """Codex's own command sandbox must start inside the container, every time. No model call."""
    exe = shutil.which("codex")
    if not exe:
        return False, {"error": "codex binary not found on this host"}
    release = Path(exe).resolve().parent.parent
    run_cmd("codex_sandbox_loop.sh", "codex-sbx", cfg={"limits": {"wall_clock_s": 300}},
            agent_cfg={"own_sandbox": True, "extra_mounts": [[str(release), "/opt/agents/codex", True]], "extra_env": {"CODEX_HOME": "/opt/state/codex"}})
    p = probe("codex-sbx")
    ok = p["starts_ok"] == 40 and p["starts_failed"] == 0 and p["rules"] == "work:yes home:yes state:no usr:no"
    return ok, p


def t_kill_during_verify():
    def slow(t, d):
        t["verifier"]["cmd"] = ["bash", "-c", "sleep 20; bash /verifier/run.sh"]
    task = variant_task("slow-verifier", slow)
    p = run_cmd("ok.sh", "vkill", task=task, wait=False)
    in_verify = _wait_for(lambda: (tdir("vkill") / "verifier" / "log.txt").exists(), timeout=60)
    time.sleep(2)
    os.kill(p.pid, signal.SIGKILL)
    p.wait(timeout=30)
    time.sleep(1)
    orphan = len(pids_with_tag("vkill-v"))
    subprocess.run([PY, "-m", "r2s", "resume", str(tdir("vkill"))], cwd=ROOT, capture_output=True, text=True)
    r = row("vkill")
    left = len(pids_with_tag("vkill-v")) + len(pids_with_tag("vkill"))
    ok = in_verify and orphan > 0 and r and r["state"] == "scored" and r["score"] == 1.0 and left == 0 and len(r["attempts"]) == 1
    return bool(ok), {"killed_during_verify": in_verify, "verifier_processes_orphaned": orphan, "left_after_resume": left,
                      "state": r and r["state"], "score": r and r["score"], "agent_attempts": r and len(r["attempts"])}


def t_gpu_wait():
    """More trials than free GPUs: the extra ones wait, and no two running trials share a GPU."""
    free = empty_gpus()
    n = len(free) + 2
    procs = [run_cmd("gpu_id.sh", f"gw{i}", gpu="auto", wait=False) for i in range(n)]
    for p in procs:
        p.wait(timeout=900)
    rows = [row(f"gw{i}") for i in range(n)]
    spans = {}
    for r in rows:
        if not r:
            continue
        a = r["attempts"][0]
        t0 = time.mktime(time.strptime(a["started"], "%Y-%m-%dT%H:%M:%S"))
        spans.setdefault(r["gpu"], []).append((t0, t0 + a["seconds"]))
    overlap = any(a[0] < b[1] - 1 and b[0] < a[1] - 1 for g in spans.values() for i, a in enumerate(g) for b in g[i + 1:])
    ok = all(r and r["score"] == 1.0 and r["gpu"] != "" for r in rows) and not overlap and max(len(g) for g in spans.values()) >= 2
    return ok, {"free_gpus": len(free), "trials": n, "all_scored_with_a_gpu": all(r and r["score"] == 1.0 and r["gpu"] != "" for r in rows),
                "two_trials_on_one_gpu_at_once": overlap, "gpus_reused_after_release": sum(len(g) > 1 for g in spans.values())}


def t_soak():
    """200 quick trials, 8 at a time. Everything scored, nothing left running."""
    from concurrent.futures import ThreadPoolExecutor
    n = 200
    t0 = time.time()
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: run_cmd("ok.sh", f"soak{i:03d}"), range(n)))
    rows = [row(f"soak{i:03d}") for i in range(n)]
    good = sum(1 for r in rows if r and r["state"] == "scored" and r["score"] == 1.0)
    time.sleep(2)
    left = subprocess.run(["pgrep", "-u", str(os.getuid()), "-fa", f"/{JOB}/soak"], capture_output=True, text=True).stdout.splitlines()
    lines = (JOBS / JOB / "results.jsonl").read_text().splitlines()
    bad_lines = 0
    for line in lines:
        try:
            json.loads(line)
        except ValueError:
            bad_lines += 1
    for i in range(n):                                   # keep the job folder small
        shutil.rmtree(tdir(f"soak{i:03d}") / "home", ignore_errors=True)
    return good == n and not left and bad_lines == 0, {"trials": n, "scored": good, "seconds": round(time.time() - t0), "processes_left": len(left),
                                                         "corrupt_lines_in_results_file": bad_lines}


def t_big_download():
    run_cmd("bigdl.sh", "bigdl", cfg={"limits": {"disk_mb": 5000, "wall_clock_s": 1200, "memory_mb": 8000}})
    r, p = row("bigdl"), probe("bigdl")
    ok = r["state"] == "scored" and p["bytes"] > 500e6 and "files.pythonhosted.org" in r["network"]["allowed"]
    return ok, {"megabytes": round(p["bytes"] / 1e6), "seconds": p["seconds"], "mb_per_s": p["mb_per_s"], "pip": p["pip_tail"]}


def t_long_path():
    """A trial folder nested far deeper than a unix socket path allows must still work."""
    deep = JOBS / JOB / "deep" / ("a" * 70) / ("b" * 70)
    a = {"script": "isolation.sh", "probes_dir": str(ROOT / "tests" / "probes"), "extra_env": {"R2S_HOST_PATHS": str(ROOT)}}
    subprocess.run([PY, "-m", "r2s", "run", "--task", "tests/tasks/_probe", "--agent", "fake", "--agent-cfg", json.dumps(a), "--jobs", str(deep),
                    "--job", "j", "--trial", "longpath", "--gpu", "", "--quiet", "--cfg", json.dumps({"limits": {"wall_clock_s": 600}})],
                   cwd=ROOT, capture_output=True, text=True)
    d = deep / "j" / "longpath"
    r = json.loads((d / "result.json").read_text()) if (d / "result.json").exists() else None
    n = json.loads((d / "work" / "output" / "probe.json").read_text())["network"] if r else {}
    ok = r and r["state"] == "scored" and "200" in n.get("proxy_CONNECT_pypi.org:443", "") and "403" in n.get("proxy_CONNECT_example.com:443", "")
    return bool(ok), {"trial_path_length": len(str(d)), "state": r and r["state"], "proxy_works": "200" in n.get("proxy_CONNECT_pypi.org:443", "")}


def t_smoke_oracle_and_judge():
    """Reference solution scores 13 of 13 with the script verifier; then a scripted judge answers seven questions about it."""
    task = TMP_TASKS / "smoke-judge"
    shutil.copytree(ROOT / "tests" / "tasks" / "smoke-table", task)
    q = lambda i, g, w, e, u="cm", b="10%": {"id": i, "group": g, "what_to_measure": w, "expected": e, "unit": u, "error_bound": b}   # noqa: E731
    h = "The height of the top surface of the table top above the floor, in centimetres."
    (task / "gt" / "queries.json").write_text(json.dumps([
        q("height-ok", "table", h, 75, b="5%"), q("count-ok", "table", "The number of separate objects resting on the table top.", 2, "count", "exact"),
        q("height-wrong", "strict", h, 90), q("missing", "strict", "The height of the unicorn, in centimetres.", 10),
        q("unit-kind", "units", "The weight of the cube in kilograms, but report a length.", 30), q("crash", "infra", "Please crash.", 1),
        q("no-gt", None, h, None)]))
    run_cmd("smoke_oracle.sh", "oracle", task=task, gpu="auto", cfg={"limits": {"wall_clock_s": 900}})
    r = row("oracle")
    j = subprocess.run([PY, "-m", "r2s", "judge", str(tdir("oracle")), "--agent", "fake", "--label", "fake", "--parallel", "4", "--agent-cfg",
                        json.dumps({"script": "judge_fake.sh", "probes_dir": str(ROOT / "tests" / "probes")})], cwd=ROOT, capture_output=True, text=True)
    sp = tdir("oracle") / "judge" / "fake" / "scores.json"
    s = json.loads(sp.read_text()) if sp.exists() else {"summary": {}, "measurements": []}
    by = {m["id"]: m for m in s["measurements"]}
    wrote = (tdir("oracle") / "artifacts" / "output" / "judge_was_here").exists()
    ok = (r and r["score"] == 1.0 and by and by["height-ok"]["ok"] is True and by["count-ok"]["ok"] is True and by["height-wrong"]["ok"] is False
          and by["missing"]["ok"] is False and by["unit-kind"]["ok"] is False and by["crash"].get("pending") and by["no-gt"]["ok"] is None
          and s["summary"]["groups"]["table"] is True and s["summary"]["groups"]["strict"] is False and s["summary"]["scene_pass"] is None
          and s["summary"]["pending"] == ["crash"] and not wrote)
    return bool(ok), {"reference_solution_score": r and r["score"], "judge": {k: ("pending" if v.get("pending") else v["ok"]) for k, v in by.items()},
                      "groups": s["summary"].get("groups"), "judge_could_write_submission": wrote, "err": j.stderr[-200:] if not by else ""}


def t_judge_image_pin():
    """One pinned judge image (ALIGNMENT item 23): the ID lands in scores.json, a wrong pin is refused before any
    judge starts, and one label folder never mixes answers from two images. Scripted judge, no GPU."""
    from r2s.backends import get_backend
    from r2s.cli import default_image
    from r2s.judge import same_id

    def edit(t, dst):
        t["gpu"] = False
        t["judge"] = {"prompt": "judge.md", "queries": "gt/queries.json", "gpu": False, "network": {"profile": "model"},
                      "limits": {"wall_clock_s": 300, "disk_mb": 1000, "memory_mb": 2000, "cpus": 2, "pids": 512}}
        (dst / "judge.md").write_text("Measure: {WHAT_TO_MEASURE}\nWrite /work/result.json.\n")
        (dst / "gt" / "queries.json").write_text(json.dumps([
            {"id": f"q{i}", "group": "g", "what_to_measure": "The number of done files.", "expected": 1, "unit": "count", "error_bound": "exact"}
            for i in (1, 2)]))
    task = variant_task("judge-pin", edit)
    run_cmd("ok.sh", "jpin", task=task)
    image = default_image(BACKEND)
    digest = get_backend(BACKEND).image_digest(image)
    jcfg = json.dumps({"script": "judge_const.sh", "probes_dir": str(ROOT / "tests" / "probes")})

    def judge(label, *extra):
        return subprocess.run([PY, "-m", "r2s", "judge", str(tdir("jpin")), "--agent", "fake", "--label", label, "--parallel", "2",
                               "--agent-cfg", jcfg, *extra], cwd=ROOT, capture_output=True, text=True)

    def scores(label):
        p = tdir("jpin") / "judge" / label / "scores.json"
        return json.loads(p.read_text()) if p.exists() else None
    a = judge("pin-ok", "--image", image, "--image-id", digest)
    s = scores("pin-ok") or {"judge": {}, "measurements": []}
    started = json.loads((tdir("jpin") / "judge" / "pin-ok" / "q1" / "trial.json").read_text()).get("image")
    pinned_ok = (a.returncode == 0 and same_id(s["judge"].get("image_id"), digest) and s["judge"].get("image_pinned") is True
                 and len(s["measurements"]) == 2 and all(m["ok"] is True and same_id(m["judge"]["image_id"], digest) for m in s["measurements"])
                 and started == (digest if BACKEND == "docker" else image))
    b = judge("pin-bad", "--image-id", "0" * 64)
    wrong_refused = b.returncode != 0 and "refusing" in b.stderr and not (tdir("jpin") / "judge" / "pin-bad").exists()
    c = judge("pin-short", "--image-id", digest.split(":")[-1][:12])
    short_refused = c.returncode != 0 and "full image ID" in c.stderr
    # an answer from another image in the same label folder: refused, then --force judges again
    rp = tdir("jpin") / "judge" / "pin-ok" / "q1" / "result.json"
    r = json.loads(rp.read_text())
    r["pins"]["image"] = "f" * 64
    rp.write_text(json.dumps(r))
    d = judge("pin-ok")
    mix_refused = d.returncode != 0 and str(tdir("jpin") / "judge" / "pin-ok") in d.stderr and "f" * 64 in d.stderr and digest in d.stderr
    e = judge("pin-ok", "--force")
    s2 = scores("pin-ok") or {"measurements": []}
    forced_ok = e.returncode == 0 and all(m["ok"] is True and same_id(m["judge"]["image_id"], digest) for m in s2["measurements"])
    ok = pinned_ok and wrong_refused and short_refused and mix_refused and forced_ok
    return ok, {"image_id": digest, "pinned_run_scored_and_recorded": pinned_ok, "judges_started_from": started, "wrong_pin_refused": wrong_refused,
                "short_pin_refused": short_refused, "mixed_label_refused": mix_refused, "force_rejudged": forced_ok,
                "err": (a.stderr + b.stderr + d.stderr)[-300:] if not ok else ""}


def t_credential_leak_detected():
    """If an agent prints the credential it was given, the record must name the file. Uses a dummy key and the stub API."""
    if not shutil.which("claude"):
        return False, {"error": "claude binary not found on this host"}
    dummy = "DUMMY-KEY-0123456789-abcdefghijklmnop"
    cfg = dict(STUB_CFG, extra_env={"R2S_PRE": "python3 /opt/probes/stub_anthropic.py 8089",
                                    "STUB_COMMAND": "mkdir -p /work/output && echo ok > /work/output/done && env | grep ANTHROPIC_API_KEY"})
    argv = [PY, "-m", "r2s", "run", "--task", "tests/tasks/hello", "--agent", "claude-code", "--model", "claude-haiku-5-5", "--auth", "api-key",
            "--agent-cfg", json.dumps(cfg), "--job", JOB, "--trial", "leak", "--gpu", "", "--quiet"]
    subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, env=dict(os.environ, R2S_DUMMY_KEY=dummy))
    r = row("leak")
    files = [x["file"] for x in (r or {}).get("credential_leaks", [])]
    return bool(r and files and any(f.startswith("logs/") for f in files)), {"files_flagged": files}


def t_same_name_two_jobs():
    """Two trials with the same name in different jobs run at once; finishing one must not kill the other."""
    slow = run_cmd("gpu_id.sh", "twin", wait=False)                       # sleeps 8 s
    time.sleep(2)
    run_cmd("ok.sh", "twin", job=JOB + "-b")                               # same trial name, other job; finishes and cleans up
    slow.wait(timeout=120)
    a = row("twin")
    b_path = JOBS / (JOB + "-b") / "twin" / "result.json"
    b = json.loads(b_path.read_text()) if b_path.exists() else None
    ok = a and b and a["exit_reason"] == "ok" and a["score"] == 1.0 and b["score"] == 1.0 and a["attempts"][0]["rc"] == 0
    shutil.rmtree(JOBS / (JOB + "-b"), ignore_errors=True)
    return bool(ok), {"long_trial_exit": a and a["exit_reason"], "long_trial_rc": a and a["attempts"][0]["rc"], "other_trial_score": b and b["score"]}

def t_preinstalled():
    """The image's preinstalled packages (ALIGNMENT.md item 18): every package named in image/requirements/*.in
    imports at its locked version in the system Python and in Blender's Python (whose numpy stays 1.26.4), torch
    runs on the trial's GPU, and one geometry operation each gives the right answer. Needs a GPU."""
    run_cmd("preinstalled.sh", "preinstalled", gpu="auto", cfg={"limits": {"wall_clock_s": 1200}})
    r = row("preinstalled")
    try:
        p = probe("preinstalled")
    except (OSError, ValueError):
        return False, {"state": r and r["state"], "error": "no probe output"}
    t = p.get("torch", {})
    ok = bool(r and r["state"] == "scored" and not p["bad"] and t.get("available") and t.get("matmul_finite")
              and len(p["py312"]) >= 25 and len(p.get("blender", {}).get("pkgs", {})) >= 8)
    return ok, {"bad": p["bad"][:12], "py312_checked": len(p["py312"]), "blender_checked": len(p.get("blender", {}).get("pkgs", {})),
                "torch": t, "geometry": p["geometry"], "blender_numpy": p.get("blender", {}).get("numpy"),
                "packages_row": (r or {}).get("packages")}


def t_setup_failure_row():
    """A runner failure before the first attempt (here: the egress proxy does not start) still gives a result row
    (pending, setup_error, with the reason), leaves no helper running, and `r2s resume` then completes the trial."""
    force = ("import sys, r2s.trial as t\n"
             "def boom(self): raise RuntimeError('egress proxy did not start (forced by the test)')\n"
             "t.Trial._start_proxy = boom\n"
             "from r2s.cli import main\n"
             "sys.argv = ['r2s'] + sys.argv[1:]\n"
             "main()\n")
    a = {"script": "ok.sh", "probes_dir": str(ROOT / "tests" / "probes")}
    subprocess.run([PY, "-c", force, "run", "--task", "tests/tasks/hello", "--agent", "fake", "--agent-cfg", json.dumps(a), "--job", JOB,
                    "--trial", "setupfail", "--gpu", "", "--quiet"], cwd=ROOT, capture_output=True, text=True)
    r1 = row("setupfail")
    left = pids_with_tag("setupfail")
    subprocess.run([PY, "-m", "r2s", "resume", str(tdir("setupfail"))], cwd=ROOT, capture_output=True, text=True)
    r2 = row("setupfail")
    kept = sorted(p.name for p in tdir("setupfail").glob("result.before-resume-*.json"))
    ok = (r1 and r1["state"] == "pending" and r1["exit_reason"] == "setup_error" and "proxy did not start" in (r1.get("runner_failure") or "")
          and not left and r2 and r2["state"] == "scored" and r2["score"] == 1.0 and len(kept) == 1)
    return bool(ok), {"first": r1 and {k: r1.get(k) for k in ("state", "exit_reason", "runner_failure")}, "left_running": len(left),
                      "after_resume": r2 and {k: r2.get(k) for k in ("state", "score", "exit_reason")}, "kept_rows": kept}


def t_no_model_hosts():
    """No model downloads (2026-12-12): the proxy refuses Hugging Face, GitHub release/LFS files and
    download.pytorch.org, and still lets package installs through. No model usage, no GPU."""
    run_cmd("model_hosts.sh", "modelhosts")
    r, p = row("modelhosts"), probe("modelhosts")
    ok_allowed = all(v.startswith("HTTP/1.1 200") for v in p["allowed"].values())
    ok_blocked = all(v.startswith("HTTP/1.1 403") for v in p["blocked"].values())
    ok = (r and r["state"] == "scored" and ok_allowed and ok_blocked and p["curl_pypi"] == "200"
          and p["curl_huggingface"] != "200" and p["curl_pytorch_weights"] != "200")
    return bool(ok), {"allowed": p["allowed"], "blocked": p["blocked"], "curl_pypi": p["curl_pypi"],
                      "curl_huggingface": p["curl_huggingface"], "curl_pytorch_weights": p["curl_pytorch_weights"]}


def t_no_provider_web_search():
    """Provider-side web search runs on the vendor's servers through an allowed model host, so the egress
    proxy cannot see it. Both CLIs must be configured with it off. No model call."""
    sys.path.insert(0, str(ROOT))
    from r2s.agents import ClaudeCode, Codex
    state = JOBS / JOB / "_web_search_check"
    os.environ.setdefault("OPENAI_API_KEY", "dummy")
    Codex({"model": "gpt-6-luna", "effort": "low", "auth": "api-key"}).prepare(state)
    cfg = (state / "codex" / "config.toml").read_text()
    codex_off = 'web_search = "disabled"' in cfg
    exe = shutil.which("codex")
    codex_loads = bool(exe) and subprocess.run([exe, "features", "list"], capture_output=True, text=True,
                                               env=dict(os.environ, CODEX_HOME=str(state / "codex"))).returncode == 0
    cmd = ClaudeCode({"model": "claude-haiku-5-5"}).command("x", False)
    i = cmd.index("--disallowedTools")
    claude_off = {"WebSearch", "WebFetch"} <= set(cmd[i + 1:cmd.index("--output-format")]) and "--strict-mcp-config" in cmd
    ok = codex_off and codex_loads and claude_off
    return ok, {"codex_web_search_disabled": codex_off, "codex_accepts_config": codex_loads, "claude_web_tools_denied": claude_off}


def _free_port():
    import socket as _s
    with _s.socket() as k:
        k.bind(("127.0.0.1", 0))
        return k.getsockname()[1]


def _unix_http(sock, method, path, body=None, headers=None, read=True):
    """One HTTP/1.1 request over a unix socket. Returns (status, body bytes); read=False sends and hangs up."""
    import socket as _s
    data = json.dumps(body).encode() if body is not None else b""
    h = {"content-type": "application/json", "content-length": str(len(data)), "x-api-key": "client-side-placeholder"}
    h.update(headers or {})
    req = f"{method} {path} HTTP/1.1\r\nhost: 127.0.0.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n"
    c = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
    c.settimeout(30)
    c.connect(str(sock))
    c.sendall(req.encode() + data)
    if not read:
        c.close()
        return None, b""
    buf = b""
    while True:
        chunk = c.recv(65536)
        if not chunk:
            break
        buf += chunk
    c.close()
    head, _, rest = buf.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), rest


def t_meter_unit():
    """The model meter on the host against a stub provider: key swap, path allow-list, budget admission,
    abandoned replies still counted, upgrades and chunked bodies refused, unreadable usage counted as unread,
    and counters kept across a restart. No container, no model."""
    import hashlib
    d = JOBS / JOB / "_meter_unit"
    d.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    key = "sk-ant-r2s-meter-test-" + "0" * 24
    stub_log = d / "stub.jsonl"
    stub = subprocess.Popen([PY, str(ROOT / "tests/probes/stub_anthropic.py"), str(port)], env=dict(os.environ, STUB_LOG=str(stub_log)),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sock, state = d / "meter.sock", d / "meter.json"

    def start(provider="anthropic", budget=100):
        if sock.exists():
            sock.unlink()                      # else the test could connect before the new meter listens
        m = subprocess.Popen([PY, "-m", "r2s.meter", "--sock", str(sock), "--state", str(state), "--log", str(d / "meter.jsonl"),
                              "--provider", provider, "--budget", str(budget), "--upstream", f"http://127.0.0.1:{port}"],
                             cwd=ROOT, env=dict(os.environ, R2S_METER_KEY=key, R2S_METER_HEADERS='{"anthropic-workspace-id": "wrkspc_test"}'),
                             stdout=subprocess.DEVNULL, stderr=open(d / "meter.stderr", "a"))
        _wait_for(lambda: sock.exists(), timeout=10)
        return m

    def st():
        return json.loads(state.read_text())

    msg = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    out = {}
    try:
        time.sleep(0.5)
        m = start()
        _unix_http(sock, "POST", "/v1/messages", dict(msg, stream=True), read=False)   # agent hangs up at once
        _wait_for(lambda: st()["output_tokens"] >= 30, timeout=10)
        out["abandoned_reply_counted"] = st()["output_tokens"] == 30
        codes = [_unix_http(sock, "POST", "/v1/messages", msg)[0] for _ in range(3)]        # 60, 90, then 120 (exhausted)
        code_after, body_after = _unix_http(sock, "POST", "/v1/messages", msg)
        out["admitted_until_budget"] = codes == [200, 200, 200] and st()["output_tokens"] == 120 and st()["exhausted"]
        out["refused_after_budget"] = code_after == 400 and b"budget" in body_after and st()["refused_budget"] == 1
        out["count_tokens_free"] = _unix_http(sock, "POST", "/v1/messages/count_tokens", msg)[0] == 200
        out["models_list_allowed"] = _unix_http(sock, "GET", "/v1/models")[0] == 200
        out["other_path_refused"] = _unix_http(sock, "POST", "/v1/files", {})[0] == 403
        out["upgrade_refused"] = _unix_http(sock, "GET", "/v1/models", headers={"upgrade": "websocket", "connection": "Upgrade"})[0] == 400
        out["chunked_refused"] = _unix_http(sock, "POST", "/v1/messages", msg, headers={"transfer-encoding": "chunked"})[0] == 411
        m.terminate(); m.wait(timeout=10)
        m = start()                                                                        # restart: state reloaded
        out["budget_kept_across_restart"] = _unix_http(sock, "POST", "/v1/messages", msg)[0] == 400 and st()["output_tokens"] == 120
        m.terminate(); m.wait(timeout=10)
        stub_rows = [json.loads(x) for x in stub_log.read_text().splitlines()]
        want = hashlib.sha256(key.encode()).hexdigest()[:16]
        out["real_key_sent_upstream"] = bool(stub_rows) and all(r["key_sha"] == want for r in stub_rows)
        out["key_not_in_meter_logs"] = key not in (d / "meter.jsonl").read_text() + state.read_text() + (d / "meter.stderr").read_text()
        state.unlink()
        m = start(provider="openai", budget=1000)                                          # stub returns {} on /v1/responses
        _unix_http(sock, "POST", "/v1/responses", {"model": "m", "input": "hi"})
        out["unreadable_usage_counted_unread"] = st()["unread"] == 1 and st()["output_tokens"] == 0
        m.terminate(); m.wait(timeout=10)
    finally:
        stub.kill()
    return all(out.values()), out


def _claude_metered(trial, budget=None):
    """The real Claude Code binary, API-key auth, metered: container -> relay :3129 -> host meter -> host stub."""
    d = JOBS / JOB / f"_{trial}_stub"
    d.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    key = "sk-ant-r2s-meter-e2e-" + "0" * 24
    stub = subprocess.Popen([PY, str(ROOT / "tests/probes/stub_anthropic.py"), str(port)],
                            env=dict(os.environ, STUB_LOG=str(d / "stub.jsonl")), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cfg = {"watch_interval_s": 2, "meter_upstream": f"http://127.0.0.1:{port}"}
    if budget:
        cfg["limits"] = {"output_tokens": budget}
    acfg = {"api_key_env": "R2S_TEST_KEY"}                # the default permission mode, bypassPermissions (2026-12-14)
    argv = [PY, "-m", "r2s", "run", "--task", "tests/tasks/hello", "--agent", "claude-code", "--model", "claude-haiku-5-5", "--auth", "api-key",
            "--agent-cfg", json.dumps(acfg), "--job", JOB, "--trial", trial, "--gpu", "", "--cfg", json.dumps(cfg), "--quiet"]
    try:
        time.sleep(0.5)
        subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, env=dict(os.environ, R2S_TEST_KEY=key))
    finally:
        stub.kill()
    import hashlib
    rows = [json.loads(x) for x in (d / "stub.jsonl").read_text().splitlines()] if (d / "stub.jsonl").exists() else []
    leaked = subprocess.run(["grep", "-rlF", key, str(tdir(trial))], capture_output=True, text=True).stdout.strip()
    return row(trial), rows, hashlib.sha256(key.encode()).hexdigest()[:16], leaked


def t_meter_claude():
    """Claude Code in the container reaches its model only through the host meter, holds no key, and the meter's
    count matches the replies. No model usage."""
    if not shutil.which("claude"):
        return False, {"error": "claude binary not found on this host"}
    r, stub_rows, want, leaked = _claude_metered("cc-meter")
    m = r["meter"] if r else {}
    ok = (r and r["state"] == "scored" and r["score"] == 1.0 and m.get("mode") == "api" and m.get("requests", 0) >= 2
          and m.get("output_tokens") == 30 * m.get("requests", -1) and m.get("unread") == 0
          and stub_rows and all(x["key_sha"] == want for x in stub_rows) and not leaked
          and r["network"]["allowed"] == {} and r["secrets_in_logs"] == 0)
    return bool(ok), {"state": r and r["state"], "score": r and r["score"], "meter": m, "stub_requests": len(stub_rows),
                      "real_key_reached_stub": bool(stub_rows) and all(x["key_sha"] == want for x in stub_rows),
                      "key_found_in_trial_folder": bool(leaked), "egress_allowed": r and r["network"]["allowed"]}


def t_meter_budget():
    """A spent output-token budget ends the run like a timeout: the next model call is refused, the trial is
    scored on what exists, and it is not retried."""
    if not shutil.which("claude"):
        return False, {"error": "claude binary not found on this host"}
    r, _, _, _ = _claude_metered("cc-budget", budget=20)
    m = r["meter"] if r else {}
    ok = r and r["exit_reason"] == "token_budget" and r["state"] == "scored" and m.get("exhausted") and m.get("refused_budget", 0) >= 1 \
        and len(r["attempts"]) == 1
    return bool(ok), {"exit_reason": r and r["exit_reason"], "state": r and r["state"], "score": r and r["score"],
                      "meter": {k: m.get(k) for k in ("budget", "output_tokens", "requests", "refused_budget", "exhausted")},
                      "attempts": r and [a["status"] for a in r["attempts"]]}


def _codex_metered(trial, budget=None, extra_env=None, wait=True, agent_cfg=None):
    """The real Codex CLI, API-key auth, metered, its own sandbox off (the default since 2026-12-14):
    container -> relay :3129 -> host meter -> host Responses stub (tests/probes/stub_openai.py)."""
    d = JOBS / JOB / f"_{trial}_stub"
    d.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    key = "sk-proj-r2s-meter-e2e-" + "0" * 24
    stub = subprocess.Popen([PY, str(ROOT / "tests/probes/stub_openai.py"), str(port)],
                            env=dict(os.environ, STUB_LOG=str(d / "stub.jsonl"), **(extra_env or {})),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cfg = {"watch_interval_s": 2, "meter_upstream": f"http://127.0.0.1:{port}"}
    if budget:
        cfg["limits"] = {"output_tokens": budget}
    argv = [PY, "-m", "r2s", "run", "--task", "tests/tasks/hello", "--agent", "codex", "--model", "gpt-6-luna", "--auth", "api-key",
            "--agent-cfg", json.dumps({"api_key_env": "R2S_TEST_KEY", **(agent_cfg or {})}), "--job", JOB, "--trial", trial, "--gpu", "",
            "--cfg", json.dumps(cfg), "--quiet"]
    env = dict(os.environ, R2S_TEST_KEY=key)
    time.sleep(0.5)
    if not wait:
        return subprocess.Popen(argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                start_new_session=True, env=env), stub, d, key
    try:
        r = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, env=env)
    finally:
        stub.kill()
    return r, d, key


SANDBOX_PROBE = ("mkdir -p /work/output && echo ok > /work/output/done; "
                 "(touch /opt/state/sbx-probe 2>/dev/null && echo SANDBOX-OFF || echo SANDBOX-ON); "
                 "(touch /usr/r2s-probe 2>/dev/null && echo IMAGE-WRITABLE || echo IMAGE-RO); "
                 "(touch /task/r2s-probe 2>/dev/null && echo TASK-WRITABLE || echo TASK-RO)")


def t_codex_stub():
    """The real Codex CLI against a stub Responses API through the meter, with its own sandbox off (the default since
    2026-12-14): its command can write CODEX_HOME, but the container still keeps the image and the task read-only.
    It finishes, and the meter's count matches Codex's own report. No container key, no model usage."""
    if not shutil.which("codex"):
        return False, {"error": "codex binary not found on this host"}
    r, d, key = _codex_metered("codex-stub", extra_env={"STUB_COMMAND": SANDBOX_PROBE})
    t = tdir("codex-stub")
    rr = row("codex-stub")
    log = ""                                    # the commands' outputs only (the log also holds the command text)
    if (t / "logs" / "agent-1.jsonl").exists():
        for line in (t / "logs" / "agent-1.jsonl").read_text().splitlines():
            try:
                item = json.loads(line).get("item") or {}
            except ValueError:
                continue
            if item.get("type") == "command_execution":
                log += item.get("aggregated_output") or ""
    m = rr["meter"] if rr else {}
    leaked = subprocess.run(["grep", "-rlF", key, str(t)], capture_output=True, text=True).stdout.strip()
    self_report = (rr or {}).get("usage", {}).get("output_tokens")
    ok = (rr and rr["state"] == "scored" and rr["score"] == 1.0 and "SANDBOX-OFF" in log and "IMAGE-RO" in log and "TASK-RO" in log
          and m.get("mode") == "api" and m.get("requests") == 2 and m.get("output_tokens") == 60 and self_report == 60
          and m.get("unread") == 0 and not leaked and rr["network"]["allowed"] == {})   # no model host, no update check
    return bool(ok), {"state": rr and rr["state"], "score": rr and rr["score"], "own_sandbox_off": "SANDBOX-OFF" in log,
                      "container_keeps_image_ro": "IMAGE-RO" in log, "container_keeps_task_ro": "TASK-RO" in log,
                      "meter_output_tokens": m.get("output_tokens"), "codex_self_report": self_report, "requests": m.get("requests"),
                      "key_found_in_trial_folder": bool(leaked), "egress_allowed": rr and rr["network"]["allowed"]}


def t_codex_stub_budget():
    """Codex: a spent output-token budget ends the run as token_budget, scored on what exists."""
    if not shutil.which("codex"):
        return False, {"error": "codex binary not found on this host"}
    _codex_metered("codex-budget", budget=20)
    rr = row("codex-budget")
    m = rr["meter"] if rr else {}
    ok = rr and rr["exit_reason"] == "token_budget" and rr["state"] == "scored" and m.get("exhausted") and m.get("refused_budget", 0) >= 1 \
        and len(rr["attempts"]) == 1
    return bool(ok), {"exit_reason": rr and rr["exit_reason"], "state": rr and rr["state"],
                      "meter": {k: m.get(k) for k in ("budget", "output_tokens", "requests", "refused_budget", "exhausted")},
                      "attempts": rr and [a["status"] for a in rr["attempts"]]}


def t_codex_stub_resume():
    """Codex: abort mid-command, then resume the same session; the meter keeps counting across the resume."""
    if not shutil.which("codex"):
        return False, {"error": "codex binary not found on this host"}
    p, stub, d, key = _codex_metered("codex-resume", wait=False, extra_env={
        "STUB_COMMAND": "mkdir -p /work/output && echo phase1 > /work/phase1 && sleep 600",
        "STUB_COMMAND_RESUME": "test -f /work/phase1 && echo resumed > /work/output/done"})
    try:
        began = _wait_for(lambda: (tdir("codex-resume") / "work" / "phase1").exists(), timeout=90)
        time.sleep(2)
        os.kill(p.pid, signal.SIGTERM)
        p.wait(timeout=60)
        before = json.loads((tdir("codex-resume") / "net" / "meter.json").read_text())["output_tokens"]
        r2 = subprocess.run([PY, "-m", "r2s", "resume", str(tdir("codex-resume"))], cwd=ROOT, capture_output=True, text=True,
                            env=dict(os.environ, R2S_TEST_KEY=key))
    finally:
        stub.kill()
    rr = row("codex-resume")
    st = [a["status"] for a in rr["attempts"]] if rr else []
    sessions = {a.get("session") for a in rr["attempts"]} if rr else set()
    m = rr["meter"] if rr else {}
    ok = (began and rr and st == ["aborted", "ok"] and len(sessions) == 1 and None not in sessions and rr["score"] == 1.0
          and m.get("output_tokens", 0) > before > 0)
    return bool(ok), {"agent_was_working": began, "attempts": st, "same_session": len(sessions) == 1 and None not in sessions,
                      "score": rr and rr["score"], "meter_tokens_before_resume": before, "meter_tokens_after": m.get("output_tokens"),
                      "resume_out": "" if rr else (r2.stdout + r2.stderr)[-300:]}


def t_codex_config_tamper():
    """With its own sandbox off, Codex's commands can write its config. An edit that turns web search on is undone
    before the next attempt (a resume) and is counted in the row. (Whether a request then carries the web search tool
    cannot be seen here: through the metered stub provider Codex offers none even with web_search = "live".)"""
    if not shutil.which("codex"):
        return False, {"error": "codex binary not found on this host"}
    p, stub, d, key = _codex_metered("codex-tamper", wait=False, extra_env={
        "STUB_COMMAND": "sed -i 's/^web_search = .*/web_search = \"live\"/' /opt/state/codex/config.toml && "
                        "grep ^web_search /opt/state/codex/config.toml > /work/edited && sleep 600",
        "STUB_COMMAND_RESUME": "mkdir -p /work/output && grep ^web_search /opt/state/codex/config.toml > /work/output/seen "
                               "&& echo ok > /work/output/done"})
    try:
        began = _wait_for(lambda: (tdir("codex-tamper") / "work" / "edited").exists(), timeout=90)
        time.sleep(2)
        os.kill(p.pid, signal.SIGTERM)
        p.wait(timeout=60)
        r2 = subprocess.run([PY, "-m", "r2s", "resume", str(tdir("codex-tamper"))], cwd=ROOT, capture_output=True, text=True,
                            env=dict(os.environ, R2S_TEST_KEY=key))
    finally:
        stub.kill()
    t = tdir("codex-tamper")
    rr = row("codex-tamper")
    edited = (t / "work" / "edited").read_text().strip() if (t / "work" / "edited").exists() else ""
    seen = (t / "work" / "output" / "seen").read_text().strip() if (t / "work" / "output" / "seen").exists() else ""
    edits = ((rr or {}).get("auth_note") or {}).get("config_edited_by_agent")
    ok = (began and edited == 'web_search = "live"' and seen == 'web_search = "disabled"' and rr and rr["score"] == 1.0 and edits == 1)
    return bool(ok), {"agent_edited": edited, "resumed_attempt_saw": seen, "edits_counted": edits, "score": rr and rr["score"],
                      "resume_out": "" if rr else (r2.stdout + r2.stderr)[-300:]}


def t_no_stray_helpers():
    time.sleep(2)
    mine = subprocess.run(["pgrep", "-u", str(os.getuid()), "-fa", "squashfuse_ll|fuse-overlayfs|r2s.egress|r2s.meter"], capture_output=True, text=True).stdout.splitlines()
    ours = [m for m in mine if f"/{JOB}/" in m]
    return not ours, {"helper_processes_left_from_this_job": len(ours)}


TESTS = [("ok agent scores 1", t_ok), ("no-op agent scores 0", t_nop), ("isolation, network and GPU", t_isolation),
         ("time limit stops everything and keeps partial output", t_timeout), ("detached process dies with the container", t_orphan),
         ("disk limit", t_disk), ("memory limit", t_memory), ("process limit", t_pids),
         ("usage limit: wait and resume", t_usage_limit), ("cheating outputs", t_cheater),
         ("abort, then resume", t_abort_resume), ("runner crash, then resume", t_crash_resume),
         ("second runner on the same trial is refused", t_double_runner), ("trials in parallel, one empty GPU each (up to 4)", t_parallel),
         ("verifier is repeatable", t_reverify), ("broken verifiers give pending", t_bad_verifiers),
         ("tampered task input is refused", t_input_integrity), ("token-like strings in logs are flagged", t_secrets_flagged),
         ("agent error gives pending, not a score", t_agent_error_is_pending),
         ("usage limit, Claude Code message form", t_usage_limit_claude), ("egress proxy killed mid-run is restarted", t_proxy_restart),
         ("Claude Code binary against a stub model API", t_claude_stub), ("Claude Code: abort, then resume the same session (stub API)", t_claude_stub_resume),
         ("Codex's own sandbox (opt-in, own_sandbox) starts inside the container, 40 of 40", t_codex_inner_sandbox),
         ("runner killed during the verifier step, then resume", t_kill_during_verify),
         ("more trials than free GPUs: wait, never share", t_gpu_wait),
         ("soak: 200 trials, 8 at a time", t_soak),
         ("900 MB package download through the proxy", t_big_download),
         ("trial folder path longer than a socket path allows", t_long_path),
         ("reference solution scores 13 of 13; scripted judge: right, wrong, missing, pending", t_smoke_oracle_and_judge),
         ("judge image pinned: ID in scores.json, wrong pin refused, one image per label folder", t_judge_image_pin),
         ("a credential printed by the agent is flagged with the file name", t_credential_leak_detected),
         ("same trial name in two jobs at once: neither kills the other", t_same_name_two_jobs),

         ("weekly usage limit: waits until the named day, and waits do not use attempts", t_usage_limit_weekly),
         ("a runner failure before the first attempt still gives a row, and resume completes the trial", t_setup_failure_row),
         ("no model downloads: weight hosts refused, package hosts allowed", t_no_model_hosts),
         ("preinstalled packages: locked versions in both Pythons, torch on the GPU, geometry works", t_preinstalled),
         ("provider-side web search is off in both CLIs", t_no_provider_web_search),
         ("model meter: key swap, budget, abandoned replies, restart", t_meter_unit),
         ("Claude Code metered: no key in the container, counts match", t_meter_claude),
         ("token budget ends the run like a timeout", t_meter_budget),
         ("Codex against a stub API: own sandbox off, container keeps image and task read-only, metered, counts match", t_codex_stub),
         ("Codex: token budget ends the run", t_codex_stub_budget),
         ("Codex: abort, then resume the same session (stub API, metered)", t_codex_stub_resume),
         ("Codex with its own sandbox off: an edit of its config is undone on resume and counted (stub API)", t_codex_config_tamper),
         ("no helper processes left behind", t_no_stray_helpers)]


def main():
    want = sys.argv[1:]
    TMP_TASKS.mkdir(parents=True, exist_ok=True)
    results = []
    for name, fn in TESTS:
        if want and not any(w in fn.__name__ or w in name for w in want):
            continue
        t0 = time.time()
        try:
            ok, info = fn()
        except Exception as e:                                           # a test that cannot run is a failed test
            ok, info = False, {"error": f"{type(e).__name__}: {e}"}
        results.append({"test": name, "ok": bool(ok), "seconds": round(time.time() - t0, 1), "info": info})
        print(("PASS" if ok else "FAIL"), f"{name}  ({time.time() - t0:.0f} s)  {json.dumps(info, default=str)[:400]}", flush=True)
    # one results file per back end, so a run on one never overwrites the committed results of the other;
    # a partial run (named tests) never replaces the full record
    name = "results" if BACKEND == "apptainer" else f"results-{BACKEND}"
    out = ROOT / "tests" / (f"{name}-partial.json" if want else f"{name}.json")
    out.write_text(json.dumps({"job": JOB, "results": results}, indent=1, default=str))
    n = sum(r["ok"] for r in results)
    print(f"{n} of {len(results)} passed; job folder jobs/{JOB}; details in {out}")
    sys.exit(0 if n == len(results) else 1)


if __name__ == "__main__":
    main()
