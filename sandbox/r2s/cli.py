"""Command line: python -m r2s run|resume|verify|show ..."""
import argparse
import fcntl
import json
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

from .trial import DISK_STOPS, RESUMABLE_EXITS, ROOT, Trial, dir_mb


_GPU_LOCKS = []        # open lock files; the kernel releases them when this process ends, however it ends


_CUDA_CHECK = ("import ctypes, sys\n"
               "c = ctypes.CDLL('libcuda.so.1')\n"
               "d, x = ctypes.c_int(), ctypes.c_void_p()\n"
               "sys.exit(0 if c.cuInit(0) == 0 and c.cuDeviceGet(ctypes.byref(d), 0) == 0 "
               "and c.cuCtxCreate_v2(ctypes.byref(x), 0, d) == 0 else 3)\n")


def gpu_healthy(idx):
    """True when a CUDA context can be created on this GPU. A card with a memory fault still shows up in
    nvidia-smi as idle and free, and every render on it fails. A machine without the CUDA library passes."""
    try:
        r = subprocess.run([sys.executable, "-c", _CUDA_CHECK], env={**os.environ, "CUDA_VISIBLE_DEVICES": str(idx)},
                           capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 or "libcuda" in r.stderr


EMPTY_MB = 500         # an empty card shows a few MB in use; more than this is somebody's work
QUIET_S = int(os.environ.get("R2S_GPU_QUIET_S", "300"))   # a GPU must have been empty this long, at every look,
                       # before we take it. Real runs keep 300 s; only tests/run_robustness.py sets it shorter.
SETTLE_S = 20          # after marking a GPU as ours: wait this long, then check that nobody else started on it
_EMPTY_SINCE = {}      # GPU index -> since when this process has seen it empty without a break
_UNHEALTHY = {}        # GPU index -> time of its last failed health check
_GPU_HOLDERS = []      # marker processes (tools/gpu_hold.py) that show our GPUs as in use


def gpu_table():
    """One row per GPU: (index, MB in use, pids of the compute processes on it). None when nvidia-smi cannot be asked."""
    def smi(query):
        return subprocess.run(["nvidia-smi", query, "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20).stdout
    try:
        cards = [[x.strip() for x in line.split(",")] for line in smi("--query-gpu=index,uuid,memory.used").strip().splitlines()]
        pids = {}
        for line in smi("--query-compute-apps=gpu_uuid,pid").splitlines():
            if line.strip():
                uuid, pid = [x.strip() for x in line.split(",")[:2]]
                pids.setdefault(uuid, []).append(int(pid))
        return [(int(idx), int(used), pids.get(uuid, [])) for idx, uuid, used in cards]
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def empty_gpus():
    """Indices of the GPUs that nobody is using, least memory in use first.

    Empty means: nvidia-smi lists no compute process on the card, and at most EMPTY_MB of its memory is in
    use. A GPU that anyone uses in part is never offered, however much memory it has free: on a shared server
    our trial would compete with that job (rule set by Bryan on 5 Dec 2026). There is no setting to relax it."""
    return [idx for used, idx in sorted((used, idx) for idx, used, pids in gpu_table() or [] if not pids and used <= EMPTY_MB)]


def _owner_is_me(pid):
    """True: a process of this user. False: someone else's. None: it is gone already."""
    try:
        return os.stat(f"/proc/{pid}").st_uid == os.getuid()
    except OSError:
        return None


def only_ours(idx):
    """Is this GPU still ours alone? True: every compute process on it belongs to this user. False: someone
    else's process is on it, or memory is in use that no process of ours explains. None: cannot tell right now."""
    for i, used, pids in gpu_table() or []:
        if i == idx:
            owners = [_owner_is_me(pid) for pid in pids]
            return False not in owners and (True in owners or used <= EMPTY_MB)
    return None


def _start_holder(idx):
    """Mark a GPU as taken: a child process (tools/gpu_hold.py) keeps a small CUDA context open on it and ends
    when this process ends, however it ends. Returns the child, or None when it could not start."""
    try:
        p = subprocess.Popen([sys.executable, str(ROOT / "tools" / "gpu_hold.py"), "--gpu", str(idx)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    ready, _, _ = select.select([p.stdout], [], [], 90)
    if ready and p.stdout.readline().strip() == b"held":
        return p
    p.kill()
    return None


def _stop_holder(p):
    if p is not None:
        try:
            p.kill()
            p.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass


def release_gpus():
    while _GPU_HOLDERS:
        _stop_holder(_GPU_HOLDERS.pop())
    while _GPU_LOCKS:
        os.close(_GPU_LOCKS.pop())


def _gpu_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False                      # another live runner holds it
    _GPU_LOCKS.append(fd)
    return True


def pick_gpu(jobs_dir):
    """An empty GPU for one trial, or "" when there is none (see empty_gpus).

    Each GPU has a lock file; holding it is a kernel file lock, so two runners of this job tree can never both
    get one GPU and a crashed runner cannot leave it taken. A GPU that fails the health check is left alone
    and looked at again ten minutes later.

    Other users of the server do not see that lock, and a trial may not touch its GPU for the first hour. So
    the GPU is also marked with a small placeholder process, and SETTLE_S later it is checked again: if
    someone else started on it in the same moment, it is given back.

    A GPU is taken only after it has been empty for QUIET_S at every look (wait_for_gpu looks every 10 s).
    Some users run one job after another on the same cards; between two of their jobs the card shows empty
    for a minute or two, and it is still theirs (seen on 5 Dec 2026: taken twice in such a gap)."""
    locks = Path(jobs_dir) / ".gpu-locks"
    locks.mkdir(parents=True, exist_ok=True)
    skip = set(filter(None, os.environ.get("R2S_SKIP_GPUS", "").split(",")))
    now, empties = time.time(), empty_gpus()
    for idx in list(_EMPTY_SINCE):
        if idx not in empties:
            del _EMPTY_SINCE[idx]
    for idx in empties:
        _EMPTY_SINCE.setdefault(idx, now)
    for idx in empties:
        if now - _EMPTY_SINCE[idx] < QUIET_S:
            continue
        if str(idx) in skip or time.time() - _UNHEALTHY.get(idx, 0) < 600:
            continue
        if not _gpu_lock(locks / f"{idx}.lock"):
            continue                      # another of our trials has it
        if not gpu_healthy(idx):
            _UNHEALTHY[idx] = time.time()
            os.close(_GPU_LOCKS.pop())
            continue
        holder = _start_holder(idx)
        time.sleep(SETTLE_S)
        if only_ours(idx) if holder is not None else idx in empty_gpus():
            if holder is not None:
                _GPU_HOLDERS.append(holder)
            return str(idx)
        _stop_holder(holder)              # someone else took it while we did
        os.close(_GPU_LOCKS.pop())
    return ""


def release_gpu_for_wait(t):
    """Before a long usage-limit wait (hours to days): give the GPU back instead of holding a card nobody uses.
    keep_gpu_empty picks an empty one again when the wait is over. The guard skips a trial with no GPU."""
    gpu = str(t.cfg.get("gpu", ""))
    if not gpu.isdigit():
        return
    t.log(f"long wait: giving GPU {gpu} back until it is over")
    # release_gpus() frees every marker and lock of this process. That is right because one `r2s run`/`resume`
    # process drives one trial. If a process ever drives several trials, key the release by GPU index instead.
    release_gpus()
    t.cfg["gpu"] = ""
    t.cfg["gpu_released"] = gpu
    t.cfg_path.write_text(json.dumps(t.cfg, indent=1))


def keep_gpu_empty(t):
    """After a long pause (a usage limit), before a trial uses its GPU again: if someone else is on that GPU
    now, give it back and wait for an empty one. After release_gpu_for_wait, always pick one again."""
    gpu = str(t.cfg.get("gpu", ""))
    if gpu == "" and t.cfg.get("gpu_released"):
        gpu = t.cfg.pop("gpu_released")
        t.log(f"wait over; choosing an empty GPU (had {gpu})")
    elif not gpu.isdigit() or only_ours(int(gpu)) is not False:
        return
    else:
        t.log(f"GPU {gpu} is in use by someone else now; waiting for an empty GPU")
    release_gpus()
    new = pick_gpu(t.dir.parent.parent)
    while new == "" and not t._abort:
        time.sleep(10)
        new = pick_gpu(t.dir.parent.parent)
    if new != "":
        t.log(f"GPU for the next attempts: {new} (was {gpu})")
        t.cfg["gpu"] = new
        t.cfg_path.write_text(json.dumps(t.cfg, indent=1))


def guard_gpu(t, every=30):
    """While a trial runs: if someone else starts using its GPU, stop the attempt cleanly, exactly as a stop
    signal would, and leave the note `gpu-vacated` in the trial folder. The lane script then continues the run
    in the same conversation once a GPU is empty. Two checks in a row have to agree."""
    def loop():
        strikes = 0
        while True:
            time.sleep(every)
            gpu = str(t.cfg.get("gpu", ""))
            if t._abort or not gpu.isdigit():
                strikes = 0
                continue
            strikes = strikes + 1 if only_ours(int(gpu)) is False else 0
            if strikes >= 2:
                t.log(f"someone else is using GPU {gpu} now; stopping this attempt to wait for an empty GPU")
                (t.dir / "gpu-vacated").write_text(time.strftime("%Y-%m-%dT%H:%M:%S") + f" GPU {gpu}\n")
                t._abort = "aborted"
                return
    threading.Thread(target=loop, daemon=True).start()


def wait_for_gpu(jobs_dir, seconds):
    gpu, t0 = pick_gpu(jobs_dir), time.time()
    while gpu == "" and time.time() - t0 < seconds:       # wait for a GPU rather than run without one
        time.sleep(10)
        gpu = pick_gpu(jobs_dir)
    return gpu


def default_image(backend, given=""):
    if backend == "docker":
        return given or os.environ.get("R2S_IMAGE", "r2s-base:0.3.1")
    return given or os.environ.get("R2S_IMAGE") or str(ROOT / "image" / ("r2s-base.dir" if (ROOT / "image" / "r2s-base.dir").is_dir() else "r2s-base.sif"))


def cmd_prepare(a):
    from .prepare import prepare
    limits = json.loads(a.limits) if a.limits else None
    out = prepare(a.scene, variant=a.variant, out=a.out or None, how=a.normalize, backend_name=a.backend,
                  image=default_image(a.backend, a.image), limits=limits, force=a.force)
    print(json.dumps(out))


def cmd_run(a):
    task_dir = Path(a.task).resolve()
    jobs = Path(a.jobs).resolve()
    trial_id = a.trial or f"{task_dir.name}__{a.agent}__{time.strftime('%m%d-%H%M%S')}-{os.getpid() % 10000}"
    image = default_image(a.backend, a.image)
    agent_cfg = {"model": a.model, "effort": a.effort, "auth": a.auth}
    agent_cfg.update(json.loads(a.agent_cfg) if a.agent_cfg else {})
    gpu = a.gpu
    if gpu == "auto":
        needs = json.loads((task_dir / "task.json").read_text()).get("gpu")
        gpu = wait_for_gpu(jobs, a.gpu_wait if needs else 0)
        if needs and gpu == "":
            sys.exit(f"no empty GPU after {a.gpu_wait} s (a GPU that anyone is using is never taken); run again with a longer --gpu-wait")
    cfg = {"trial_id": trial_id, "task_dir": str(task_dir), "agent": a.agent, "agent_cfg": agent_cfg, "image": image,
           "backend": a.backend, "gpu": gpu, "quiet": a.quiet}
    cfg.update(json.loads(a.cfg) if a.cfg else {})
    t = Trial(jobs / a.job / trial_id, cfg)
    if a.gpu == "auto" and gpu != "":
        t.gpu_recheck = keep_gpu_empty
        t.gpu_release = release_gpu_for_wait
        guard_gpu(t)
    row = t.run()
    _report(row, t)


def cmd_resume(a):
    t = Trial(a.trial_dir)
    if a.disk_mb:
        # A disk stop is ours, not the model's: raise the limit and go on in the same session.
        t.cfg["limits"] = {**t.cfg.get("limits", {}), "disk_mb": int(a.disk_mb)}
        t.cfg_path.write_text(json.dumps(t.cfg, indent=1))
        t.limits["disk_mb"] = int(a.disk_mb)
        t.log(f"disk limit for the next attempts: {a.disk_mb} MB")
    if t.status.get("exit_reason") in DISK_STOPS:
        used = dir_mb([t.dir / "work", t.dir / "home", t.dir / "tmp", t.dir / "state"])
        if used >= t.limits["disk_mb"]:
            sys.exit(f"this trial already holds {used} MB, at or over its disk limit of {t.limits['disk_mb']} MB: "
                     f"resume with a larger --disk-mb")
    if t.status["state"] == "done" and not a.continue_agent:
        try:
            prev = json.loads((t.dir / "result.json").read_text())
        except (OSError, ValueError):
            prev = {}
        if prev.get("exit_reason") not in RESUMABLE_EXITS:
            row = t.run(resume=True)                       # finished (or invalid): reports the row, waits for no GPU
            _report(row, t)
            return
    want = a.gpu
    if want is None:
        # Not given: a trial that started without a GPU stays without one (scripted tests, CPU-only runs);
        # one that had a GPU gets an empty one again.
        want = "auto" if str(t.cfg.get("gpu", "")) != "" else ""
    if want and t.task.get("gpu"):
        # The GPU of the first start may be taken or gone by now: choose again for the attempts that follow.
        gpu = want
        if gpu == "auto":
            gpu = wait_for_gpu(t.dir.parent.parent, a.gpu_wait)
            if gpu == "":
                sys.exit(f"no empty GPU after {a.gpu_wait} s (a GPU that anyone is using is never taken); run again with a longer --gpu-wait")
        if str(t.cfg.get("gpu", "")) != gpu:
            t.log(f"GPU for the next attempts: {gpu} (was {t.cfg.get('gpu', '')})")
            t.cfg["gpu"] = gpu
            t.cfg_path.write_text(json.dumps(t.cfg, indent=1))
        if want == "auto":
            t.gpu_recheck = keep_gpu_empty
            t.gpu_release = release_gpu_for_wait
            guard_gpu(t)
    if a.continue_agent:
        # Send the agent back in, in the same conversation: after it stopped on an error, or finished without
        # everything the task asks for. The earlier attempts stay in the record.
        if t.status["state"] in ("running", "waiting_for_limit"):
            sys.exit("this trial is still running or waiting; plain `resume` continues it")
        if not t.status.get("session"):
            sys.exit("this trial has no agent conversation to continue")
        if (t.dir / "result.json").exists():
            os.replace(t.dir / "result.json", t.dir / f"result.before-continue-{time.strftime('%m%d-%H%M%S')}.json")
        t.status["state"] = "interrupted"
        if a.message:
            t.status["next_message"] = a.message
        t._save_status()
    row = t.run(resume=True)
    _report(row, t)


def cmd_verify(a):
    """Collect and score again without running the agent (after a verifier change)."""
    t = Trial(a.trial_dir)
    manifest = t.collect()
    verdict = t.verify()
    row = t.finish(manifest, verdict)
    _report(row, t)


def cmd_judge(a):
    """Run the agent judge on a finished trial: one container per question, then score against the private values."""
    from .judge import run_judges
    agent_cfg = {"model": a.model, "effort": a.effort, "auth": a.auth}
    agent_cfg.update(json.loads(a.agent_cfg) if a.agent_cfg else {})
    try:
        out = run_judges(a.trial_dir, a.agent, agent_cfg, parallel=a.parallel, only=a.only.split(",") if a.only else None,
                         label=a.label or None, force=a.force, image=a.image or None, image_id=a.image_id or None)
    except RuntimeError as e:
        sys.exit(f"r2s judge: {e}")
    print(json.dumps({"trial": out["trial"], "judge": out["judge"], "seconds": out["seconds"], **out["summary"]}))
    for m in out["measurements"]:
        mark = "pending" if m.get("pending") else ("ok " if m["ok"] else ("--" if m["ok"] is None else "BAD"))
        print(f"  {mark:7s} {m['id']:34s} expected {m['expected']} {m['unit'] or ''}  got {m['got']} {m['got_unit'] or ''}  {m.get('why', '')}")


def _report(row, t):
    if row is None:
        print(json.dumps({"trial": t.name, "state": "interrupted", "dir": str(t.dir)}))
        sys.exit(3)
    keep = ("trial", "task", "agent", "model", "state", "score", "all_pass", "exit_reason", "active_s")
    out = {k: row.get(k) for k in keep} | ({"runner_failure": row["runner_failure"]} if row.get("runner_failure") else {})
    print(json.dumps(out | {"dir": str(t.dir)}))
    if row.get("state") == "invalid":
        sys.exit(4)                                        # the task is broken: a script must not count this as a run


def main():
    ap = argparse.ArgumentParser(prog="r2s")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="make a task from one collected scene (a folder with scene.json and its video)")
    p.add_argument("scene", help="the scene folder (or its scene.json)")
    p.add_argument("--variant", default="any", choices=["any", "blender", "openusd"],
                   help="which inference prompt: any (default; OpenUSD, .blend or .glb), blender or openusd")
    p.add_argument("--out", default="", help="task folder to write (default: tasks/<scene_id>-<variant>)")
    p.add_argument("--normalize", default="image", choices=["image", "host"],
                   help="normalise the video inside the image (default; same ffmpeg everywhere) or with the host's ffmpeg")
    p.add_argument("--limits", default="", help='JSON merged into the task limits, e.g. \'{"wall_clock_s": 3600}\'')
    p.add_argument("--image", default="")
    p.add_argument("--backend", default=os.environ.get("R2S_BACKEND", "apptainer"), choices=["apptainer", "docker"])
    p.add_argument("--force", action="store_true", help="replace an existing task folder (the old one is kept beside it)")
    p.set_defaults(fn=cmd_prepare)
    r = sub.add_parser("run", help="run one trial: agent, collect, verify")
    r.add_argument("--task", required=True)
    r.add_argument("--agent", required=True, choices=["codex", "claude-code", "antigravity", "fake"])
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
    r.add_argument("--gpu-wait", type=int, default=900, help="seconds to wait for an empty GPU with --gpu auto")
    r.add_argument("--quiet", action="store_true")
    r.set_defaults(fn=cmd_run)
    s = sub.add_parser("resume", help="continue an interrupted trial in the same session")
    s.add_argument("trial_dir")
    s.add_argument("--continue-agent", action="store_true", help="send the agent back into a trial that stopped on an error or without all outputs")
    s.add_argument("--message", default="", help="with --continue-agent: what to tell the agent (default: continue the original task)")
    s.add_argument("--gpu", default=None, help="GPU for the attempts that follow: 'auto' (an empty GPU, chosen now; the default for a "
                   "trial that started with a GPU), an index, or '' for the one the trial started on (the default for a trial "
                   "that started without a GPU)")
    s.add_argument("--gpu-wait", type=int, default=900, help="seconds to wait for an empty GPU with --gpu auto")
    s.add_argument("--disk-mb", type=int, default=0, help="a new disk limit for the attempts that follow (after a stop "
                   "for disk, which is never counted against the model)")
    s.set_defaults(fn=cmd_resume)
    v = sub.add_parser("verify", help="collect and score an existing trial again")
    v.add_argument("trial_dir")
    v.set_defaults(fn=cmd_verify)
    j = sub.add_parser("judge", help="score a finished trial with an agent judge (runs on a subscription login like the solver)")
    j.add_argument("trial_dir")
    j.add_argument("--agent", required=True, choices=["codex", "claude-code", "antigravity", "fake"])
    j.add_argument("--model", default="")
    j.add_argument("--effort", default="high", help="reasoning effort (default high; Bryan, 2026-12-14). The model is not fixed")
    j.add_argument("--auth", default="subscription", choices=["subscription", "api-key"])
    j.add_argument("--agent-cfg", default="")
    j.add_argument("--parallel", type=int, default=2)
    j.add_argument("--only", default="", help="comma-separated question ids")
    j.add_argument("--label", default="", help="folder name under <trial>/judge/ (default: agent-model)")
    j.add_argument("--force", action="store_true", help="judge again even where an answer exists")
    j.add_argument("--image", default=os.environ.get("R2S_JUDGE_IMAGE", ""),
                   help="image every judge starts in (default: R2S_JUDGE_IMAGE, else the solver's image); recorded in scores.json")
    j.add_argument("--image-id", default=os.environ.get("R2S_JUDGE_IMAGE_ID", ""),
                   help="pin: refuse to judge unless the image's ID is exactly this (64 hex characters, 'sha256:' optional; "
                        "default R2S_JUDGE_IMAGE_ID). Apptainer: sha256 of the .sif. Docker: `docker image inspect --format {{.Id}}`")
    j.set_defaults(fn=cmd_judge)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
