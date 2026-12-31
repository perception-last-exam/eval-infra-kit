"""One trial: stage the task, run the agent in a container, collect its output, score it in a
separate container, and write one result row.

Layout of a trial folder:
  trial.json      what was asked for, with digests of everything that could change the result
  status.json     where the trial is (for resume after a crash)
  work/ home/ tmp/ state/     the agent's /work, home, /tmp and CLI state
  net/egress.jsonl            every outbound request, allowed or refused
  logs/                       agent output per attempt, runner log
  artifacts/                  sanitised copy of the declared outputs, with manifest.json
  verifier/out/result.json    what the verifier wrote
  result.json                 the row
"""
import fcntl
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from .agents import CONTINUE_LIMIT, CONTINUE_STOP, count_secrets, find_values, get_agent

INCOMPLETE = ("You ended your turn before the task was complete: {missing} is not in output/ yet. Continue from where "
              "you stopped and complete everything the original instructions ask for in output/.")
from .backends import ContainerSpec, Mount, get_backend, pids_with_tag, sha256_file

ROOT = Path(__file__).resolve().parent.parent
PROFILES = {
    "none": [],
    "model": [],     # only the agent's own model hosts
    # No model downloads (Bryan, 2026-12-12): no Hugging Face; GitHub for source only (git, archives, raw files),
    # so release files and LFS objects are refused; no download.pytorch.org (it also serves torch-hub weights;
    # PyTorch itself installs from PyPI). PyPI can still carry weights inside a package: see tools/weight_audit.py.
    "installs": ["pypi.org", "files.pythonhosted.org", "github.com", "codeload.github.com", "raw.githubusercontent.com",
                 "download.blender.org"],
}
# disk_mb only stops a runaway writer before it harms the machine; it is never a difficulty knob. Real runs used up
# to about 25 GB (Gemini 4 Neon, Dec 2026), so 100 GB leaves wide room (Bryan, 2026-12-15: be generous with disk).
DEFAULT_LIMITS = {"wall_clock_s": 3600, "disk_mb": 100000, "memory_mb": 32000, "cpus": 8, "pids": 4096,
                  # max_attempts counts attempts in which the agent worked; an attempt that ended on a usage limit
                  # is a wait and counts toward max_limit_waits instead. One wait may last up to max_limit_wait_s,
                  # long enough for a weekly limit (Claude Code names the day it resets).
                  "max_attempts": 12, "max_limit_waits": 48, "max_limit_wait_s": 8 * 86400, "flake_retries": 2,
                  "host_free_mb": 3000}      # stop the agent before a shared disk runs completely full
BASE_PATH = "/home/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def thread_env(cpus):
    """Size the common thread pools to the container's CPU limit. Without this, NumPy/BLAS, PyTorch and friends
    start one thread per core of the HOST (192 here), the threads count against the container's process limit, and
    a child process (e.g. Blender started from a Python that already imported torch) can no longer start threads
    (ALIGNMENT.md item 19). An agent can still set them itself."""
    n = str(max(1, int(cpus or 1)))
    return {k: n for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_MAX_THREADS",
                           "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "RAYON_NUM_THREADS")}


def now():
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def tree_digest(paths):
    """sha256 over relative names and contents of files under the given paths (sorted)."""
    h = hashlib.sha256()
    for base in paths:
        base = Path(base)
        files = [base] if base.is_file() else sorted(p for p in base.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        for f in files:
            h.update(str(f.relative_to(base.parent)).encode() + b"\0")
            h.update(sha256_file(f).encode() + b"\0")
    return h.hexdigest()


def dir_mb(paths):
    try:
        r = subprocess.run(["du", "-sm", "--apparent-size", *map(str, paths)], capture_output=True, text=True, timeout=120)
        return sum(int(line.split()[0]) for line in r.stdout.splitlines() if line.split())
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return -1


def trial_tag(trial_dir):
    """Name of a trial's container and of everything it starts. Unique per trial folder: two jobs may both
    have a trial called "table-height", and cleaning up one must never touch the other."""
    d = Path(trial_dir).resolve()
    return f"{d.name}-{hashlib.sha256(str(d).encode()).hexdigest()[:10]}"


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


class TaskInvalid(RuntimeError):
    """The task itself is broken (an input that does not match input.sha256, a staged input or the instruction
    missing). Not an infrastructure failure: it fails the same way every time, so the row is "invalid" and
    resume does not retry it."""


# A disk stop is ours, never the model's (Bryan, 2026-12-15: "not penalize agents for using much space"): the
# run is not scored (its numbers are kept aside as provisional) and can be resumed once the limit is raised
# (`r2s resume --disk-mb N`) or the shared disk has room again.
DISK_STOPS = ("disk_limit", "host_disk_low")
INFRA_EXITS = ("error", "runner_error", "setup_error", "attempt_limit", "aborted", "flake") + DISK_STOPS
RESUMABLE_EXITS = ("setup_error", "runner_error") + DISK_STOPS


class Trial:
    gpu_recheck = None        # set by the command line: called after a long pause, before the GPU is used again
    gpu_release = None        # set by the command line: called before a usage-limit wait longer than release_gpu_after_s

    def __init__(self, trial_dir, config=None):
        self.dir = Path(trial_dir).resolve()
        self.cfg_path = self.dir / "trial.json"
        if config is not None:
            self.dir.mkdir(parents=True, exist_ok=False)
            self.cfg = config
            self.cfg_path.write_text(json.dumps(config, indent=1))
        else:
            self.cfg = json.loads(self.cfg_path.read_text())
        self.task_dir = Path(self.cfg["task_dir"])
        self.task = json.loads((self.task_dir / "task.json").read_text())
        self.limits = {**DEFAULT_LIMITS, **self.task.get("limits", {}), **self.cfg.get("limits", {})}
        self.backend = get_backend(self.cfg.get("backend", "apptainer"))
        self.agent = get_agent(self.cfg["agent"], self.cfg.get("agent_cfg", {}))
        self.agent.metered = self._meter_mode() == "api"
        self.name = self.cfg["trial_id"]
        self.tag = trial_tag(self.dir)
        self.status = self._load_status()
        self._abort = None
        self._log_lock = threading.Lock()

    # ---------- bookkeeping ----------
    def _load_status(self):
        p = self.dir / "status.json"
        if p.exists():
            return json.loads(p.read_text())
        return {"state": "created", "attempts": [], "active_s": 0.0, "created": now()}

    def _save_status(self):
        tmp = self.dir / "status.json.tmp"
        tmp.write_text(json.dumps(self.status, indent=1, default=str))
        os.replace(tmp, self.dir / "status.json")

    def log(self, msg):
        with self._log_lock:
            (self.dir / "logs").mkdir(exist_ok=True)
            with open(self.dir / "logs" / "runner.log", "a") as f:
                f.write(f"{now()} {msg}\n")
        if not self.cfg.get("quiet"):
            print(f"[{self.name}] {msg}", flush=True)

    def pins(self):
        image = self.cfg["image"]
        return {
            "image": self.backend.image_digest(image),
            "sandbox": tree_digest([ROOT / "r2s"]),
            "task": tree_digest([self.task_dir / "task.json", self.task_dir / self.task["instruction"],
                                 self.task_dir / self.task.get("input_dir", "input")]),
            "verifier": tree_digest([self.task_dir / self.task["verifier"]["dir"], self.task_dir / self.task["verifier"]["gt_dir"]])
            if self.task.get("verifier") else None,
        }

    # ---------- containers ----------
    def _agent_spec(self, cmd, env):
        d = self.dir
        mounts = [Mount(str(d / "work"), "/work"), Mount(str(d / "tmp"), "/tmp"), Mount(str(d / "tmp" / "shm"), "/dev/shm"),
                  Mount(str(d / "state"), "/opt/state"), Mount(str(self.task_dir / self.task.get("input_dir", "input")), "/task", ro=True),
                  Mount(str(self.sock_dir), "/run/r2s"), Mount(str(ROOT / "r2s" / "incontainer"), "/opt/r2s", ro=True)]
        mounts += self.agent.mounts()
        acfg = self.cfg.get("agent_cfg", {})
        for m in acfg.get("extra_mounts", []):
            mounts.append(Mount(str(Path(m[0]).resolve()), m[1], ro=bool(m[2]) if len(m) > 2 else True))
            if m[1].startswith("/work/"):                       # a mount inside /work needs its folder to exist there
                (d / "work" / m[1][len("/work/"):]).mkdir(parents=True, exist_ok=True)
        env = dict(env)
        env.update(acfg.get("extra_env", {}))
        path = BASE_PATH
        if env.get("PATH_PREPEND"):
            path = env.pop("PATH_PREPEND") + ":" + path
        proxy = "http://127.0.0.1:3128"
        env.update({"PATH": path, "TMPDIR": "/tmp", "LANG": "C.UTF-8", "TERM": "dumb",
                    "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy, "ALL_PROXY": proxy,
                    "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                    "PIP_USER": "1", "PIP_BREAK_SYSTEM_PACKAGES": "1", "PYTHONUSERBASE": "/home/agent/.local",
                    "PIP_NO_CACHE_DIR": "1",       # pip's cache is a second copy of every package, counted against the disk limit
                    "CUDA_CACHE_PATH": "/home/agent/.nv/ComputeCache", "CUDA_CACHE_MAXSIZE": "2147483648",
                    "OPTIX_CACHE_PATH": "/home/agent/.cache/optix",
                    "R2S_TASK": self.task["id"]})
        for k, v in thread_env(self.limits.get("cpus")).items():
            env.setdefault(k, v)                            # agent cfg extra_env may choose its own
        gpu = str(self.cfg.get("gpu", "")) if self.task.get("gpu") else ""
        if gpu != "":
            # nvidia-smi inside the container lists only this trial's GPU (see incontainer/nvidia-smi).
            env["R2S_GPU"] = gpu
            mounts.append(Mount(str(ROOT / "r2s" / "incontainer" / "nvidia-smi"), "/usr/local/bin/nvidia-smi", ro=True))
        if self.agent.own_sandbox and self.backend.root_unbindable:
            env["R2S_PRIVATE_MOUNTS"] = "1"
        return ContainerSpec(name=self.tag, scratch=str(d / ".runner"), image=self.cfg["image"], cmd=["bash", "/opt/r2s/entry.sh", *cmd], mounts=mounts,
                             env=env, workdir="/work", home=Mount(str(d / "home"), "/home/agent"),
                             network="none", gpu=gpu, memory_mb=self.limits["memory_mb"], cpus=self.limits["cpus"],
                             pids=self.limits["pids"], nested_sandbox=self.agent.own_sandbox)

    LOCK_NAMES = ("py312.lock", "blender-py311.lock")

    def _image_locks(self):
        """Copy the package locks of the image this trial runs on into <trial>/image-locks/, so its package record
        compares with what the image really holds, not with whatever the repo has later (ALIGNMENT.md item 18).
        They are read out of the image once per image digest into a cache shared by the job tree
        (<jobs>/.image-locks/<digest>/, under a file lock), not once per trial: 8 parallel trials each starting
        two containers just to read two files overloaded the Docker daemon (Docker side, 2026-12-13). Never fails
        the trial; without locks the record simply has no overrides."""
        dst = self.dir / "image-locks"
        if dst.is_dir():
            return
        try:
            digest = self.backend.image_digest(self.cfg["image"])
            safe = "".join(c if c.isalnum() else "_" for c in digest)[:80] or "unknown"
            root = self.dir.parent.parent / ".image-locks"
            cache = root / safe
            cache.mkdir(parents=True, exist_ok=True)
            with open(root / f"{safe}.flock", "w") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                if not (cache / ".done").exists():
                    for name in self.LOCK_NAMES:
                        data = self.backend.read_file(self.cfg["image"], f"/opt/r2s-pkgs/requirements/{name}")
                        if data:
                            (cache / name).write_bytes(data)
                    (cache / ".done").write_text(now() + "\n")
            tmp = self.dir / "image-locks.part"
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir()
            for name in self.LOCK_NAMES:
                if (cache / name).is_file():
                    shutil.copyfile(cache / name, tmp / name)
            os.replace(tmp, dst)
        except Exception as e:                             # noqa: BLE001
            self.log(f"could not copy the image's package locks: {type(e).__name__}: {e}")

    def _meter_mode(self):
        """"api": model calls go through the host meter (r2s/meter.py) and the container holds no key. Used
        for API-key runs. "self": subscription logins, which a third party may not intermediate, so token
        counts come from the agent's own report. "off": metering disabled, or a test points the agent at
        its own endpoint (agent_cfg base_url)."""
        acfg = self.cfg.get("agent_cfg", {})
        if self.cfg.get("meter") is False or acfg.get("base_url") or self.cfg["agent"] == "fake":
            return "off"
        return "api" if acfg.get("auth") == "api-key" else "self"

    def _start_meter(self):
        net = self.dir / "net"
        sock = self.sock_dir / "meter.sock"          # beside the proxy socket, under a short path (see sock_dir); mounted at /run/r2s
        provider, key, headers = self.agent.meter_upstream()
        budget = self.limits.get("output_tokens")
        argv = [sys.executable, "-m", "r2s.meter", "--sock", str(sock), "--state", str(net / "meter.json"),
                "--log", str(net / "meter.jsonl"), "--provider", provider]
        if budget:
            argv += ["--budget", str(int(budget))]
        if self.cfg.get("meter_upstream"):                     # tests: a stub instead of the provider
            argv += ["--upstream", self.cfg["meter_upstream"]]
        if sock.exists():
            sock.unlink()
        # The key reaches the meter through its environment only: never argv, never the container.
        env = dict(os.environ, R2S_METER_KEY=key, R2S_METER_HEADERS=json.dumps(headers))
        proc = subprocess.Popen(argv, cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=open(self.dir / "logs" / "meter.stderr", "a"))
        deadline = time.time() + float(self.cfg.get("proxy_start_s", 30))      # as for the egress proxy, below
        while time.time() < deadline:
            if sock.exists():
                self._meter = proc
                return proc
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        proc.kill()
        try:
            proc.wait(timeout=5)                     # reap it: a real exit code below, and no zombie left behind
        except subprocess.TimeoutExpired:
            pass
        raise RuntimeError(f"model meter did not start (exit {proc.poll()}; see logs/meter.stderr)")

    def meter_state(self):
        p = self.dir / "net" / "meter.json"
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return None

    @property
    def sock_dir(self):
        """Folder that holds the proxy socket; the only part of the proxy the container sees. It lives under a
        short path, not in the trial folder: a unix socket path is limited to about 107 characters, and trial
        folders can be nested deeper than that (a judge run sits inside the trial it scores)."""
        base = os.environ.get("XDG_RUNTIME_DIR") or ""
        if not (base and os.access(base, os.W_OK)):
            base = "/tmp"
        return Path(base) / f"r2s-{os.getuid()}" / hashlib.sha256(str(self.dir).encode()).hexdigest()[:16]

    def _start_proxy(self):
        net = self.dir / "net"
        net.mkdir(parents=True, exist_ok=True)
        self.sock_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.sock_dir.parent, 0o700)
        os.chmod(self.sock_dir, 0o700)
        sock = self.sock_dir / "egress.sock"
        netcfg = self.task.get("network", {})
        allow = list(dict.fromkeys(self.agent.allow_hosts() + PROFILES[netcfg.get("profile", "model")] + netcfg.get("extra_hosts", [])))
        self.allow = allow
        if sock.exists():
            sock.unlink()
        proc = subprocess.Popen([sys.executable, "-m", "r2s.egress", "--sock", str(sock), "--log", str(net / "egress.jsonl"),
                                 "--allow", ",".join(allow)], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=open(self.dir / "logs" / "egress.stderr", "a"))
        # A fresh Python can take several seconds to start on a loaded host (8 trials starting at once on a shared
        # server lost ~5% of a 200-trial soak to the old 5 s wait). Wait up to 30 s, but stop at once if it died.
        deadline = time.time() + float(self.cfg.get("proxy_start_s", 30))
        while time.time() < deadline:
            if sock.exists():
                self._proxy = proc
                return proc
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        proc.kill()
        try:
            proc.wait(timeout=5)                     # reap it: a real exit code below, and no zombie left behind
        except subprocess.TimeoutExpired:
            pass
        raise RuntimeError(f"egress proxy did not start (exit {proc.poll()}; see logs/egress.stderr)")

    def _watch(self, proc, spec, t0, stop_evt, verdict):
        """Stops the container when the time or disk budget is used up, or on abort."""
        interval = float(self.cfg.get("watch_interval_s", 15))
        d = self.dir
        while not stop_evt.wait(interval):
            if proc.poll() is not None:
                return
            if getattr(self, "_proxy", None) is not None and self._proxy.poll() is not None:
                self.log("the egress proxy died; restarting it")
                self.status["proxy_restarts"] = self.status.get("proxy_restarts", 0) + 1
                try:
                    self._start_proxy()
                except RuntimeError as e:
                    self.log(f"could not restart the egress proxy: {e}")
            if getattr(self, "_meter", None) is not None and self._meter.poll() is not None:
                self.log("the model meter died; restarting it (its counters are kept in net/meter.json)")
                self.status["meter_restarts"] = self.status.get("meter_restarts", 0) + 1
                try:
                    self._start_meter()
                except RuntimeError as e:
                    self.log(f"could not restart the model meter: {e}")
            active = self.status["active_s"] + (time.time() - t0)
            reason = None
            if self._abort:
                reason = self._abort
            elif active > self.limits["wall_clock_s"]:
                reason = "timeout"
            else:
                mb = dir_mb([d / "work", d / "home", d / "tmp", d / "state"])
                (d / "heartbeat").write_text(json.dumps({"t": now(), "active_s": round(active), "disk_mb": mb}))
                if mb > self.limits["disk_mb"]:
                    reason = "disk_limit"
                elif shutil.disk_usage(d).free >> 20 < self.limits["host_free_mb"]:
                    self.log(f"the disk that holds this trial has under {self.limits['host_free_mb']} MB free")
                    reason = "host_disk_low"
            if reason:
                verdict["reason"] = reason
                self.log(f"stopping the container: {reason}")
                verdict["left"] = self.backend.stop(proc, spec)
                return

    def _limits_ok(self):
        if "limits_enforced" not in self.status:
            probe = ContainerSpec(name=self.tag + "-p", image=self.cfg["image"], cmd=["true"], workdir="/", network="host",
                                  memory_mb=256, cpus=1, pids=64)
            argv, env = self.backend.argv_env(probe)
            r = subprocess.run(argv, env=env, capture_output=True, text=True)
            self.status["limits_enforced"] = r.returncode == 0
            if r.returncode != 0:
                self.log("this host cannot set memory/CPU/process limits for containers; running without them: " + r.stderr.strip()[-200:])
        return self.status["limits_enforced"]

    def _run_attempt(self, n, cmd, env):
        d = self.dir
        spec = self._agent_spec(cmd, env)
        if not self._limits_ok():
            spec.memory_mb = spec.cpus = spec.pids = 0
        out_p, err_p = d / "logs" / f"agent-{n}.jsonl", d / "logs" / f"agent-{n}.stderr"
        t0 = time.time()
        verdict = {}
        with open(out_p, "ab") as out, open(err_p, "ab") as err:
            proc = self.backend.start(spec, out, err)
            self.status.update(state="running", runner_pid=os.getpid(), container_pid=proc.pid)
            self._save_status()
            stop_evt = threading.Event()
            w = threading.Thread(target=self._watch, args=(proc, spec, t0, stop_evt, verdict), daemon=True)
            w.start()
            rc = proc.wait()
            stop_evt.set()
            w.join(timeout=60)
        left = verdict.get("left", []) + self.backend.reap(spec)
        secs = time.time() - t0
        self.status["active_s"] += secs
        o = self.agent.outcome(rc, out_p, err_p)
        ms = self.meter_state() if self.agent.metered else None
        if ms and ms.get("exhausted") and o["status"] != "ok":
            o["status"] = "token_budget"            # like a timeout: scored on what exists, never retried
        if verdict.get("reason"):
            o["status"] = verdict["reason"]
        rec = {"n": n, "rc": rc, "seconds": round(secs, 1), "status": o["status"], "started": datetime.fromtimestamp(t0).strftime("%Y-%m-%dT%H:%M:%S"),
               "leftover_pids": len(left), "session": self.agent.session}
        for k in ("sandbox_flakes", "detail"):
            if o.get(k):
                rec[k] = o[k]
        if o.get("reset"):
            rec["reset"] = o["reset"].strftime("%Y-%m-%dT%H:%M:%S")
        self.status["attempts"].append(rec)
        self.status["session"] = self.agent.session
        self._save_status()
        self.log(f"attempt {n}: {o['status']} (rc {rc}, {secs:.0f} s)")
        return o

    # ---------- phases ----------
    def run_agent(self):
        d = self.dir
        for sub in ("work", "home", "tmp/shm", "state", "net", "logs"):
            (d / sub).mkdir(parents=True, exist_ok=True)
        self._check_inputs()
        self._seed_gpu_cache()
        for name in self.task.get("stage", []):      # inputs the prompt expects in the working folder
            dst = d / "work" / name
            src = self.task_dir / self.task.get("input_dir", "input") / name
            if not dst.exists():
                if not src.is_file():
                    raise TaskInvalid(f"task input {name} (listed in stage) is missing")
                shutil.copyfile(src, dst)
        self.agent.session = self.status.get("session")
        ins = self.task_dir / self.task.get("instruction", "")
        if not self.task.get("instruction") or not ins.is_file():
            raise TaskInvalid(f"task instruction {self.task.get('instruction')!r} is missing")
        instruction = ins.read_text()
        self._proxy = None
        self._meter = None
        final = None
        # Everything from here on runs inside the try/finally below: if setting up fails (the proxy or the meter does
        # not start, say), the credentials the agent was given are still removed and helpers already started stop.
        try:
            env = self.agent.prepare(d / "state")
            self._image_locks()
            self._start_proxy()
            if self.agent.metered:
                self._start_meter()
            message = self.status.pop("next_message", None)
            flakes = 0
            nudges = int(self.status.get("nudges", 0))
            while True:
                n = len(self.status["attempts"]) + 1
                waits = sum(1 for a in self.status["attempts"] if a.get("status") == "usage_limit")
                if n - 1 - waits >= self.limits["max_attempts"]:
                    final = "attempt_limit"
                    break
                if waits >= self.limits.get("max_limit_waits", 48):
                    self.log(f"{waits} usage-limit waits; giving up")
                    final = "attempt_limit"
                    break
                resume = n > 1 and (self.agent.session is not None or self.cfg["agent"] == "fake")
                if n > 1:
                    env = self.agent.prepare(d / "state")     # credentials may have been renewed on the host
                o = self._run_attempt(n, self.agent.command(instruction, resume, message), env)
                s = o["status"]
                if s == "usage_limit":
                    wait = max(0.0, (o["reset"] - datetime.now()).total_seconds()) + float(self.cfg.get("limit_margin_s", 120))
                    wait = min(wait, self.limits["max_limit_wait_s"])
                    if "limit_wait_override_s" in self.cfg:
                        wait = float(self.cfg["limit_wait_override_s"])
                    self.status["state"] = "waiting_for_limit"
                    self.status["wake"] = datetime.fromtimestamp(time.time() + wait).strftime("%Y-%m-%dT%H:%M:%S")
                    self._save_status()
                    self.log(f"usage limit; waiting {wait:.0f} s, then resuming the same session")
                    if self.gpu_release and self.task.get("gpu") and wait > float(self.cfg.get("release_gpu_after_s", 3600)):
                        self.gpu_release(self)        # hold no card for hours or days (Bryan: only fully empty GPUs, held while used)
                    end = time.time() + wait
                    while time.time() < end and not self._abort:
                        time.sleep(min(5, max(0.1, end - time.time())))
                    if not self._abort and self.gpu_recheck and self.task.get("gpu"):
                        self.gpu_recheck(self)        # other people may have taken the GPU during the wait
                    if self._abort:
                        final = self._abort
                        break
                    message = CONTINUE_LIMIT
                    continue
                if s == "flake" and flakes < self.limits["flake_retries"]:
                    flakes += 1
                    message = CONTINUE_STOP
                    time.sleep(10)
                    continue
                missing = self.missing_required() if s == "ok" else []
                if missing and self.agent.session and nudges < int(self.task.get("incomplete_nudges", 0)):
                    # The agent said it was done but a required file is not there. Tell it which, and nothing
                    # else: no hint about quality or content reaches it.
                    nudges += 1
                    self.status["nudges"] = nudges
                    self.log(f"required output missing ({', '.join(missing)}); asking the agent to continue ({nudges})")
                    message = INCOMPLETE.format(missing=", ".join(missing))
                    continue
                final = s
                break
        finally:
            for helper in (getattr(self, "_meter", None),):
                if helper is not None:
                    helper.terminate()
                    try:
                        helper.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        helper.kill()
            proxy = getattr(self, "_proxy", None)
            if proxy is not None:
                proxy.terminate()
                try:
                    proxy.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proxy.kill()
            shutil.rmtree(self.sock_dir, ignore_errors=True)
            note = self.agent.cleanup(d / "state")
            if note:
                self.status["auth_note"] = note
            self.status["exit_reason"] = final or self._abort or "runner_error"
            self.status["state"] = "agent_done" if final and final != "aborted" else "interrupted"
            self._save_status()
        return final

    def missing_required(self):
        """Names of required outputs that are not in /work yet. task.json: "required": [{"name": ..., "glob": ...}]."""
        miss = []
        for r in self.task.get("required", []):
            if not any((self.dir / "work").glob(r["glob"])):
                miss.append(r.get("name") or r["glob"])
        return miss

    def _seed_gpu_cache(self):
        """Blender compiles its GPU kernels on first use (minutes for CUDA) and caches them in the home
        folder. A fresh home per trial would pay that every time, so start from a pre-warmed copy."""
        warm = ROOT / "image" / "gpu-cache"
        if not self.task.get("gpu") or not warm.is_dir():
            return
        for name, dst in (("ComputeCache", self.dir / "home" / ".nv" / "ComputeCache"), ("optix", self.dir / "home" / ".cache" / "optix")):
            if (warm / name).is_dir() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(warm / name, dst)

    def _check_inputs(self):
        man = self.task_dir / "input.sha256"
        if not man.exists():
            return
        for line in man.read_text().splitlines():
            if not line.strip():
                continue
            digest, rel = line.split(None, 1)
            if sha256_file(self.task_dir / rel.strip()) != digest:
                raise TaskInvalid(f"task input {rel} does not match input.sha256")

    def collect(self):
        """Copy declared outputs out of /work: regular files only, links and special files skipped."""
        src_root = self.dir / "work"
        dst_root = self.dir / "artifacts"
        if dst_root.exists():
            shutil.rmtree(dst_root)
        dst_root.mkdir()
        cap = int(self.task.get("artifact_cap_mb", 20000)) << 20
        files, skipped, total = [], [], 0
        for rel in self.task.get("outputs", ["output"]):
            base = src_root / rel
            try:
                st = os.lstat(base)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                skipped.append({"path": rel, "why": "symlink"})
                continue
            walk = [(base.parent, [], [base.name])] if stat.S_ISREG(st.st_mode) else os.walk(base, followlinks=False)
            for cur, dirs, names in walk:
                cur = Path(cur)
                for dn in list(dirs):
                    if os.path.islink(cur / dn):
                        skipped.append({"path": str((cur / dn).relative_to(src_root)), "why": "symlink"})
                        dirs.remove(dn)
                for name in sorted(names):
                    p = cur / name
                    r = str(p.relative_to(src_root))
                    try:
                        s = os.lstat(p)
                    except OSError:
                        continue
                    if not stat.S_ISREG(s.st_mode):
                        skipped.append({"path": r, "why": "symlink" if stat.S_ISLNK(s.st_mode) else "special file"})
                        continue
                    if total + s.st_size > cap:
                        skipped.append({"path": r, "why": "over the artifact size cap"})
                        continue
                    out = dst_root / r
                    out.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
                    h = hashlib.sha256()
                    with os.fdopen(fd, "rb") as fi, open(out, "wb") as fo:
                        while True:
                            b = fi.read(1 << 20)
                            if not b:
                                break
                            h.update(b)
                            fo.write(b)
                    os.chmod(out, 0o644)
                    total += s.st_size
                    files.append({"path": r, "bytes": s.st_size, "sha256": h.hexdigest()})
        manifest = {"files": files, "skipped": skipped, "bytes": total}
        (self.dir / "artifacts.manifest.json").write_text(json.dumps(manifest, indent=1))
        self.log(f"collected {len(files)} files, {total >> 20} MB, skipped {len(skipped)}")
        return manifest

    def verify(self):
        v = self.task.get("verifier")
        if not v:
            return {"state": "pending", "why": "task has no verifier"}
        d = self.dir
        vdir = d / "verifier"
        if vdir.exists():
            shutil.rmtree(vdir)
        for sub in ("out", "tmp", "home"):
            (vdir / sub).mkdir(parents=True)
        mounts = [Mount(str(d / "artifacts"), "/submission", ro=True), Mount(str(self.task_dir / v["gt_dir"]), "/gt", ro=True),
                  Mount(str(self.task_dir / v["dir"]), "/verifier", ro=True), Mount(str(vdir / "out"), "/out"),
                  Mount(str(vdir / "tmp"), "/tmp")]
        if (ROOT / "r2s" / "verifier").is_dir():
            mounts.append(Mount(str(ROOT / "r2s" / "verifier"), "/opt/r2s", ro=True))
        if v.get("needs_task_input"):
            mounts.append(Mount(str(self.task_dir / self.task.get("input_dir", "input")), "/task", ro=True))
        venv = {"PATH": BASE_PATH, "TMPDIR": "/tmp", "LANG": "C.UTF-8", **thread_env(v.get("cpus", 4))}
        venv.update(self.cfg.get("verifier_env", {}))
        spec = ContainerSpec(name=self.tag + "-v", scratch=str(d / ".runner"), image=self.cfg.get("verifier_image") or self.cfg["image"], cmd=v["cmd"], mounts=mounts,
                             env=venv, workdir="/out",
                             home=Mount(str(vdir / "home"), "/home/agent"), network="none",
                             gpu=str(self.cfg.get("gpu", "")) if v.get("gpu") else "",
                             memory_mb=v.get("memory_mb", 16000), cpus=v.get("cpus", 4), pids=v.get("pids", 1024))
        t0 = time.time()
        with open(vdir / "log.txt", "wb") as log:
            proc = self.backend.start(spec, log, subprocess.STDOUT)
            try:
                rc = proc.wait(timeout=v.get("timeout_s", 900))
                timed_out = False
            except subprocess.TimeoutExpired:
                timed_out, rc = True, -1
            self.backend.stop(proc, spec)
        for scratch in ("tmp", "home"):                       # the verifier's scratch can hold a full copy of the submission
            shutil.rmtree(vdir / scratch, ignore_errors=True)
        res_p = vdir / "out" / "result.json"
        out = {"state": "pending", "seconds": round(time.time() - t0, 1), "rc": rc}
        if timed_out:
            out["why"] = "verifier timed out"
        elif not res_p.is_file() or res_p.is_symlink():
            out["why"] = "verifier wrote no result"
        else:
            try:
                r = json.loads(res_p.read_text())
                if r.get("state") not in ("scored", "no_submission") or not isinstance(r.get("score"), (int, float)) or not 0 <= r["score"] <= 1:
                    raise ValueError("bad state or score")
                out.update(r)
            except (ValueError, OSError) as e:
                out["why"] = f"verifier result unreadable: {e}"
        self.log(f"verifier: {out['state']}" + (f", score {out.get('score')}" if out["state"] != "pending" else f" ({out.get('why')})"))
        return out

    def net_summary(self):
        allow, deny = {}, {}
        p = self.dir / "net" / "egress.jsonl"
        if p.exists():
            for line in p.read_text().splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("verdict") == "allow":
                    allow[e["host"]] = allow.get(e["host"], 0) + 1
                elif e.get("verdict") == "deny":
                    k = e.get("host") or e.get("request") or e.get("reason")
                    deny[k] = deny.get(k, 0) + 1
        return {"allowed": allow, "denied": deny}

    def finish(self, manifest, verdict):
        d = self.dir
        logs = sorted((d / "logs").glob("agent-*.jsonl"))
        text_files = ([p for p in (d / "logs").iterdir() if p.is_file()]
                      + [p for p in (d / "artifacts").rglob("*") if p.is_file() and p.stat().st_size < 5 << 20])
        kept = text_files + [p for p in (d / "state").rglob("*") if p.is_file()]
        leaks = [{"file": str(Path(h["file"]).relative_to(d)), "count": h["count"]} for h in find_values(kept, self.agent.secrets)]
        self.status["credential_leaks"] = leaks
        infra = self.status.get("exit_reason") in INFRA_EXITS
        meter = {"mode": self._meter_mode(), **(self.meter_state() or {})}
        state, score, provisional = verdict.get("state", "pending"), verdict.get("score"), None
        if infra and state != "pending":
            # The agent ended on an error it did not get past, or we stopped it for disk: keep the numbers, but do
            # not count them.
            provisional = {"state": state, "score": score, "all_pass": verdict.get("all_pass")}
            if self.status.get("exit_reason") in DISK_STOPS:
                provisional["why"] = ("stopped for disk, which is never held against the model: resume with a larger "
                                      "--disk-mb" if self.status["exit_reason"] == "disk_limit" else
                                      "stopped because the shared disk was nearly full: free space, then resume")
            state, score = "pending", None
        if meter.get("unread") and state != "pending":
            # The meter could not read the usage of a reply, so the budget is not known to hold: not counted.
            provisional = {"state": state, "score": score, "all_pass": verdict.get("all_pass"), "why": "meter could not read usage"}
            state, score = "pending", None
        row = {
            "trial": self.name, "task": self.task["id"], "agent": self.cfg["agent"], "agent_version": self.agent.version(),
            "model": self.cfg.get("agent_cfg", {}).get("model"), "effort": self.cfg.get("agent_cfg", {}).get("effort"),
            "auth": self.cfg.get("agent_cfg", {}).get("auth"), "backend": self.backend.name,
            "state": state, "score": score, "all_pass": verdict.get("all_pass") if not provisional else None,
            "provisional": provisional, "limits_enforced": self.status.get("limits_enforced"),
            "measurements": verdict.get("measurements"), "verifier": {k: verdict.get(k) for k in ("seconds", "rc", "why") if verdict.get(k) is not None},
            "exit_reason": self.status.get("exit_reason"), "agent_errored": infra, "runner_failure": self.status.get("runner_failure"),
            "attempts": self.status["attempts"], "active_s": round(self.status["active_s"], 1),
            "usage": self.agent.usage(logs), "network": self.net_summary(),
            "artifacts": {"files": len(manifest["files"]), "bytes": manifest["bytes"], "skipped": manifest["skipped"]},
            "disk_mb": dir_mb([d / "work", d / "home", d / "tmp", d / "state"]),
            "secrets_in_logs": count_secrets(text_files), "credential_leaks": leaks, "credentials_left": [str(p.relative_to(d)) for p in (d / "state").rglob("auth.json")] + [str(p.relative_to(d)) for p in (d / "state").rglob(".credentials.json")] + [str(p.relative_to(d)) for p in (d / "home").rglob("antigravity-oauth-token")],
            "auth_note": self.status.get("auth_note"), "proxy_restarts": self.status.get("proxy_restarts", 0),
            "meter": meter, "meter_restarts": self.status.get("meter_restarts", 0),
            "gpu": self.cfg.get("gpu"), "pins": self.pins(),
            "created": self.status.get("created"), "finished": now(),
        }
        try:                                               # which packages the trial ran with (never fails a run)
            from . import packages
            pk = packages.scan(d, d / "image-locks")
            (d / "packages.json").write_text(json.dumps(pk, indent=1))
            row["packages"] = {"locks": pk["locks"], **pk["summary"]}
        except Exception as e:                             # noqa: BLE001
            row["packages"] = {"error": f"{type(e).__name__}: {e}"}
        # model weights (not allowed): recorded for a person to read, never a score. artifacts/ is a copy of work/output, judge/ is ours
        from .weights import check as weight_check
        row["weights"] = weight_check(d, d / "weights.json", skip=("artifacts", "judge"))
        if row["weights"]["flagged"] or row["weights"].get("error"):
            self.log(f"model weights check: {row['weights']} (see weights.json)")
        (d / "result.json").write_text(json.dumps(row, indent=1, default=str))
        self.status["state"] = "done"
        self._save_status()
        job_file = d.parent / "results.jsonl"
        with open(job_file, "a") as f:                     # several trials of one job may finish at once
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(row, default=str) + "\n")
        return row

    def run(self, resume=False):
        def on_signal(signum, frame):
            self._abort = "aborted"
            self.log(f"signal {signum}: stopping after the current check")
        old = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            if self.status["state"] == "done":
                row = json.loads((self.dir / "result.json").read_text())
                if resume and row.get("exit_reason") == "task_invalid":
                    self.log(f"not resuming: the task is invalid ({row.get('runner_failure')}); fix the task and start a new trial")
                if not (resume and row.get("exit_reason") in RESUMABLE_EXITS):
                    return row
                # a trial that ended on a runner failure can be continued: keep its row aside, go on from its state
                os.replace(self.dir / "result.json", self.dir / f"result.before-resume-{time.strftime('%m%d-%H%M%S')}.json")
                self.status["state"] = "interrupted"
                self._save_status()
            if resume:
                other = self.status.get("runner_pid")
                if self.status["state"] in ("running", "waiting_for_limit") and other and other != os.getpid() and _alive(other):
                    raise RuntimeError(f"runner {other} is still working on this trial")
                if self.status["state"] == "running":
                    n = len(self.status["attempts"]) + 1
                    self.agent.outcome(-9, self.dir / "logs" / f"agent-{n}.jsonl", self.dir / "logs" / f"agent-{n}.stderr")
                    self.status["attempts"].append({"n": n, "rc": None, "status": "runner_died", "session": self.agent.session or self.status.get("session")})
                    self.status["session"] = self.agent.session or self.status.get("session")
                    self._save_status()
                left = pids_with_tag(self.tag) + pids_with_tag(self.tag + "-v")
                for pid in left:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                # A container held by a daemon (Docker) outlives its runner; the back end removes it by name.
                left = left + self.backend.reap(ContainerSpec(name=self.tag, image=self.cfg["image"], cmd=[]))
                self.log(f"resuming; killed {len(left)} leftover processes or containers; {len(self.status['attempts'])} attempts so far")
            if self.status["state"] != "agent_done":
                try:
                    final = self.run_agent()
                except TaskInvalid as e:
                    # The task, not the infrastructure: same failure on every try, so not pending and not resumable.
                    self.log(f"task invalid: {e}")
                    self.status["exit_reason"] = "task_invalid"
                    self.status["runner_failure"] = str(e)[:500]
                    self._save_status()
                    return self.finish({"files": [], "bytes": 0, "skipped": 0}, {"state": "invalid", "why": str(e)[:300]})
                except Exception as e:                     # noqa: BLE001
                    # Counted, not lost: a pending row (infrastructure, not the agent) with the reason. Resumable.
                    why = f"{type(e).__name__}: {e}"
                    self.log(f"runner failure: {why}")
                    self.status["exit_reason"] = "runner_error" if self.status["attempts"] else "setup_error"
                    self.status["runner_failure"] = why[:500]
                    self._save_status()
                    manifest = {"files": [], "bytes": 0, "skipped": 0}
                    return self.finish(manifest, {"state": "pending", "why": why[:300]})
                if final in (None, "aborted"):
                    self.log("interrupted; run `r2s resume` on this trial folder to continue")
                    return None
            manifest = self.collect()
            verdict = self.verify()
            return self.finish(manifest, verdict)
        finally:
            for s, h in old.items():
                signal.signal(s, h)
