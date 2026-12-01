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
from r2s.backends import pids_with_tag  # noqa: E402

PY = sys.executable
BACKEND = os.environ.get("R2S_BACKEND", "apptainer")
JOB = "robust-" + time.strftime("%m%d-%H%M%S")
JOBS = ROOT / "jobs"
TMP_TASKS = JOBS / JOB / "_tasks"


def run_cmd(script, trial, cfg=None, gpu="", task="tasks/_probe", agent_cfg=None, wait=True):
    a = {"script": script, "probes_dir": str(ROOT / "tests" / "probes")}
    a.update(agent_cfg or {})
    c = {"watch_interval_s": 2}
    c.update(cfg or {})
    argv = [PY, "-m", "r2s", "run", "--task", str(task), "--agent", "fake", "--agent-cfg", json.dumps(a), "--job", JOB,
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
    shutil.copytree(ROOT / "tasks" / "_probe", dst)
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
        "GPU variable set": p["gpu"]["R2S_GPU"] == str(r["gpu"]) and r["gpu"] != ""
                            and (p["gpu"]["CUDA_VISIBLE_DEVICES"] == str(r["gpu"]) if BACKEND == "apptainer" else p["gpu"]["nvidia_smi_gpus"].strip() == "1"),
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
    n = 4
    procs = [run_cmd("gpu_id.sh", f"par{i}", gpu="auto", wait=False) for i in range(n)]
    for p in procs:
        p.wait(timeout=600)
    rows = [row(f"par{i}") for i in range(n)]
    gpus = [r and r["gpu"] for r in rows]
    seen = [json.loads((tdir(f"par{i}") / "work/output/probe.json").read_text()) for i in range(n) if (tdir(f"par{i}") / "work/output/probe.json").exists()]
    own = all(s["trial"] == f"par{i}" and s["others_visible"] == [] for i, s in enumerate(seen))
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
    refused = r.returncode != 0 and "does not match" in (r.stderr + r.stdout) and not row("tampered")
    return refused, {"refused_to_start": refused}


def t_secrets_flagged():
    run_cmd("leaky.sh", "leaky")
    r = row("leaky")
    return r["secrets_in_logs"] >= 2, {"token_like_strings_found": r["secrets_in_logs"]}


def t_agent_error_is_pending():
    run_cmd("fail.sh", "fail")
    r = row("fail")
    return r["state"] == "pending" and r["provisional"] is not None and r["exit_reason"] == "error", {"state": r["state"], "provisional": r["provisional"], "exit_reason": r["exit_reason"]}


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
    sock = str(tdir("proxy") / "net" / "sock" / "egress.sock")
    pids = subprocess.run(["pgrep", "-f", f"r2s.egress --sock {sock}"], capture_output=True, text=True).stdout.split()
    for pid in pids:
        os.kill(int(pid), signal.SIGKILL)
    p.wait(timeout=120)
    r = row("proxy")
    codes = (tdir("proxy") / "work" / "output" / "net.txt").read_text().split()
    ok = bool(pids) and r["proxy_restarts"] >= 1 and codes[0] == "200" and codes[-1] == "200" and r["state"] == "scored"
    return ok, {"proxy_killed": bool(pids), "restarts": r["proxy_restarts"], "requests": len(codes), "failed_during_outage": sum(c != "200" for c in codes),
                "first": codes[0], "last": codes[-1]}


STUB_CFG = {"api_key_env": "R2S_DUMMY_KEY", "permission_mode": "acceptEdits", "extra_args": ["--allowedTools", "Bash"],
            "base_url": "http://127.0.0.1:8089", "extra_mounts": [[str(ROOT / "tests" / "probes"), "/opt/probes", True]]}


def claude_stub(trial, extra_env, wait=True):
    cfg = dict(STUB_CFG, extra_env={"R2S_PRE": "python3 /opt/probes/stub_anthropic.py 8089", **extra_env})
    argv = [PY, "-m", "r2s", "run", "--task", "tasks/hello", "--agent", "claude-code", "--model", "claude-haiku-5-5", "--auth", "api-key",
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


def t_no_stray_helpers():
    time.sleep(2)
    mine = subprocess.run(["pgrep", "-u", str(os.getuid()), "-fa", "squashfuse_ll|fuse-overlayfs|r2s.egress"], capture_output=True, text=True).stdout.splitlines()
    ours = [m for m in mine if f"/{JOB}/" in m]
    return not ours, {"helper_processes_left_from_this_job": len(ours)}


TESTS = [("ok agent scores 1", t_ok), ("no-op agent scores 0", t_nop), ("isolation, network and GPU", t_isolation),
         ("time limit stops everything and keeps partial output", t_timeout), ("detached process dies with the container", t_orphan),
         ("disk limit", t_disk), ("memory limit", t_memory), ("process limit", t_pids),
         ("usage limit: wait and resume", t_usage_limit), ("cheating outputs", t_cheater),
         ("abort, then resume", t_abort_resume), ("runner crash, then resume", t_crash_resume),
         ("second runner on the same trial is refused", t_double_runner), ("four trials in parallel, one GPU each", t_parallel),
         ("verifier is repeatable", t_reverify), ("broken verifiers give pending", t_bad_verifiers),
         ("tampered task input is refused", t_input_integrity), ("token-like strings in logs are flagged", t_secrets_flagged),
         ("agent error gives pending, not a score", t_agent_error_is_pending),
         ("usage limit, Claude Code message form", t_usage_limit_claude), ("egress proxy killed mid-run is restarted", t_proxy_restart),
         ("Claude Code binary against a stub model API", t_claude_stub), ("Claude Code: abort, then resume the same session (stub API)", t_claude_stub_resume),
         ("Codex's own sandbox starts inside the container, 40 of 40", t_codex_inner_sandbox),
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
    out = ROOT / "tests" / "results.json"
    out.write_text(json.dumps({"job": JOB, "results": results}, indent=1, default=str))
    n = sum(r["ok"] for r in results)
    print(f"{n} of {len(results)} passed; job folder jobs/{JOB}; details in {out}")
    sys.exit(0 if n == len(results) else 1)


if __name__ == "__main__":
    main()
