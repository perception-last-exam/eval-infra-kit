"""A Harbor environment for Apptainer hosts without Docker, with what our GPU tasks need and Harbor's own Singularity
back end lacks (harbor 0.27.0: no GPU, no network control, no CPU limit, every agent command cut at 600 s).

  PYTHONPATH=<kit>/harbor harbor run -p <task> -a codex -m openai/<model> \
      -e r2s_harbor.env:ApptainerEnvironment --ek gpu=4 --ek auto_mounting=true \
      --ek image_map='r2s-base:0.3.1=/path/r2s-base.sif'

One trial = one container, held open by a small command server inside it (execd.py), so every command shares the
container's limits:
  - root inside (Apptainer --fakeroot: root of a user namespace, which is our own account on the host), as in Harbor
    and Terminal-Bench 4.1; host files invisible (--containall); a writable layer per trial (--overlay, scratch_root);
  - no network: only loopback (--net --network none). The one way out is a host-side proxy (egress.py) whose policy
    follows Harbor's phases: public for setup, the task's allow-list for the agent, nothing for the verifier;
  - CPU, memory and task limits on a systemd user scope around the container (Apptainer refuses cgroup limits
    together with --fakeroot); disk (storage_mb) checked every 30 s, the container stopped when it is over;
  - one GPU, chosen by the caller (--ek gpu=<index>): --nv plus CUDA_VISIBLE_DEVICES, and an nvidia-smi that lists only
    that GPU. The caller makes sure it is empty (this environment does not share or pick GPUs).
The image comes from environment/Dockerfile, interpreted here (FROM, COPY, RUN, WORKDIR, ENV, ARG, USER):
FROM is mapped to a .sif with --ek image_map, or pulled once with `apptainer pull docker://...` into image_cache.
"""
import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentCapabilities, EnvironmentResourceCapabilities
from harbor.environments.options import EnvironmentOptions
from harbor.models.task.config import NetworkMode, NetworkPolicy

HERE = Path(__file__).resolve().parent
_PICK = None              # one GPU pick at a time in this Harbor process (r2s's picker keeps process-wide lists)
NVIDIA_SMI = HERE.parent.parent / "sandbox" / "r2s" / "incontainer" / "nvidia-smi"
RELAY_PORT = 3128
BASE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_MAX_THREADS",
               "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "RAYON_NUM_THREADS")


class StorageLimitExceededError(RuntimeError):
    pass


class ApptainerOptions(EnvironmentOptions):
    image_map: str | None = None        # "ref=/path/a.sif;ref2=/path/b.sif" for Dockerfile FROM lines
    image_cache: str | None = None      # where `apptainer pull` puts .sif files for unmapped FROM images
    gpu: str | int | None = None        # host GPU index for tasks with gpus > 0, or "auto": an EMPTY one, picked as r2s does
    scratch_root: str | None = None     # writable layers, /tmp and /dev/shm of each container (default /dev/shm/<user>-harbor)
    keep_scratch: bool = False
    storage_check_s: int = 30


def _rmtree(p):
    def onerr(func, path, exc):
        try:
            os.chmod(os.path.dirname(path), 0o700)
            os.chmod(path, 0o700)
            func(path)
        except OSError:
            pass
    shutil.rmtree(p, onerror=onerr)


def _du_bytes(paths):
    total = 0
    for root in paths:
        for dp, dns, fns in os.walk(root, onerror=lambda e: None):
            for n in fns:
                try:
                    st = os.lstat(os.path.join(dp, n))
                    total += st.st_blocks * 512
                except OSError:
                    pass
    return total


class ApptainerEnvironment(BaseEnvironment):
    options_model = ApptainerOptions
    options: ApptainerOptions

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        o = self.options
        # Every option can also come from the environment (R2S_HARBOR_IMAGE_MAP, _GPU, _SCRATCH_ROOT), because some
        # Harbor commands (`harbor job regrade`) cannot pass --ek options to a custom environment.
        if o.image_map is None:
            o.image_map = os.environ.get("R2S_HARBOR_IMAGE_MAP")
        if o.gpu is None:
            o.gpu = os.environ.get("R2S_HARBOR_GPU")
        if o.scratch_root is None:
            o.scratch_root = os.environ.get("R2S_HARBOR_SCRATCH_ROOT")
        self._scratch_root = Path(o.scratch_root or f"/dev/shm/{os.environ.get('USER', 'user')}-harbor")
        self._image_map = {}
        for part in (o.image_map or "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                self._image_map[k.strip()] = v.strip()
        self._proc = None           # systemd-run ... apptainer exec ... execd.py
        self._proxy = None
        self._watch = None
        self._storage_exceeded = None
        self._dockerfile = None
        self._workdir = "/"
        self._docker_env = {}
        self._user = None
        tag = hashlib.sha256(f"{self.session_id}-{self.environment_name}-{id(self)}".encode()).hexdigest()[:12]
        self._tag = f"hb-{tag}"
        self._scratch = self._scratch_root / self._tag
        self._run = self._scratch_root / "s" / tag[:8]          # short path: unix socket names are limited

    # ---- what Harbor asks about this environment
    @staticmethod
    def type() -> str:
        return "apptainer-r2s"

    @classmethod
    def resource_capabilities(cls) -> EnvironmentResourceCapabilities:
        return EnvironmentResourceCapabilities(cpu_limit=True, memory_limit=True, fractional_cpus=True)

    @property
    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(gpus=True, disable_internet=True, network_allowlist=True,
                                       network_allowlist_hostnames=True, network_allowlist_wildcard_hostnames=True,
                                       network_allowlist_ipv4_addresses=True, network_allowlist_ipv6_addresses=True,
                                       dynamic_network_policy=True, mounted=True)

    def _validate_definition(self):
        df = self.environment_dir / "Dockerfile"
        if not df.is_file() and not (self.task_env_config.docker_image or "").endswith(".sif"):
            raise FileNotFoundError(f"{df} not found (or set docker_image to a .sif)")

    # ---- the image: a small Dockerfile interpreter
    def _parse_dockerfile(self):
        df = self.environment_dir / "Dockerfile"
        if not df.is_file():
            return {"from": self.task_env_config.docker_image, "steps": []}
        text = re.sub(r"\\\n", " ", df.read_text())
        base, steps, args = None, [], {}
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            ins, _, rest = line.partition(" ")
            ins, rest = ins.upper(), rest.strip()
            for k, v in args.items():
                rest = rest.replace("${" + k + "}", v).replace("$" + k, v)
            if ins == "FROM":
                base = rest.split()[0]
            elif ins == "ARG":
                k, _, v = rest.partition("=")
                args[k.strip()] = v.strip().strip('"')
            elif ins in ("COPY", "ADD"):
                toks = [t for t in shlex.split(rest) if not t.startswith("--")]
                if ins == "ADD" and any(t.startswith(("http://", "https://")) for t in toks):
                    raise ValueError("ADD from a URL is not supported by the Apptainer environment")
                steps.append(("COPY", toks[:-1], toks[-1]))
            elif ins == "RUN":
                steps.append(("RUN", rest))
            elif ins == "WORKDIR":
                steps.append(("WORKDIR", rest))
            elif ins == "ENV":
                if "=" in rest.split()[0]:
                    for t in shlex.split(rest):
                        k, _, v = t.partition("=")
                        steps.append(("ENV", k, v))
                else:
                    k, _, v = rest.partition(" ")
                    steps.append(("ENV", k, v.strip()))
            elif ins == "USER":
                steps.append(("USER", rest))
            elif ins in ("LABEL", "EXPOSE", "CMD", "ENTRYPOINT", "SHELL", "HEALTHCHECK", "STOPSIGNAL", "VOLUME"):
                continue
            else:
                raise ValueError(f"Dockerfile instruction {ins} is not supported by the Apptainer environment")
        return {"from": base, "steps": steps}

    async def _resolve_image(self, ref, force):
        if not ref:
            raise ValueError("no FROM image")
        if ref in self._image_map:
            p = Path(self._image_map[ref])
        elif ref.endswith(".sif"):
            p = Path(ref)
        else:
            cache = Path(self.options.image_cache or self._scratch_root / "images")
            cache.mkdir(parents=True, exist_ok=True)
            p = cache / (re.sub(r"[^A-Za-z0-9._-]", "_", ref) + ".sif")
            if force or not p.exists():
                proc = await asyncio.create_subprocess_exec("apptainer", "pull", "--force", str(p), f"docker://{ref}",
                                                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                out, _ = await proc.communicate()
                if proc.returncode != 0:
                    raise RuntimeError(f"apptainer pull docker://{ref} failed: {out.decode()[-2000:]}")
        if not p.is_file():
            raise FileNotFoundError(f"image for {ref!r} not found: {p} (map it with --ek image_map='{ref}=/path.sif')")
        return p

    # ---- network policy: written to a file the host proxy re-reads
    def _write_policy(self, policy: NetworkPolicy):
        mode = policy.network_mode.value if hasattr(policy.network_mode, "value") else str(policy.network_mode)
        data = {"mode": mode, "hosts": list(policy.allowed_hosts or [])}
        tmp = self._run / "policy.json.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self._run / "policy.json")
        self.logger.debug(f"network policy now {data}")
        try:
            with open(self._log_dir() / "network-policy.jsonl", "a") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), **data}) + "\n")
        except OSError:
            pass

    async def _apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        self._write_policy(network_policy)

    def _log_dir(self):
        d = (Path(self.trial_paths.trial_dir) / f"env-{self.environment_name or 'main'}").resolve()
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---- start / stop
    def _gpu(self):
        if self._effective_gpus <= 0 or self.options.gpu in (None, ""):
            return ""
        return getattr(self, "_picked", "") if str(self.options.gpu) == "auto" else str(self.options.gpu)

    async def _pick_gpu(self):
        """r2s's picker (sandbox/r2s/cli.py): only a GPU nobody uses, empty for R2S_GPU_QUIET_S (300 s) at every look,
        healthy, locked, and marked with a small placeholder process. Waits up to R2S_HARBOR_GPU_WAIT_S (2 h)."""
        global _PICK
        sys.path.insert(0, str(HERE.parent.parent / "sandbox"))
        from r2s import cli as r2scli
        if _PICK is None:
            _PICK = asyncio.Lock()
        async with _PICK:
            locks = self._scratch_root / "gpu-locks"
            gpu = await asyncio.to_thread(r2scli.wait_for_gpu, str(locks), float(os.environ.get("R2S_HARBOR_GPU_WAIT_S", 7200)))
            if not gpu:
                raise RuntimeError("no empty GPU within the wait (R2S_HARBOR_GPU_WAIT_S); not starting on a GPU someone else uses")
            self._gpu_lock = r2scli._GPU_LOCKS.pop()
            self._gpu_holder = r2scli._GPU_HOLDERS.pop() if r2scli._GPU_HOLDERS else None
            self._picked = gpu
            self.logger.warning(f"picked empty GPU {gpu}")

    def _release_gpu(self):
        if getattr(self, "_gpu_holder", None) is not None:
            from r2s import cli as r2scli
            r2scli._stop_holder(self._gpu_holder)
            self._gpu_holder = None
        if getattr(self, "_gpu_lock", None) is not None:
            os.close(self._gpu_lock)
            self._gpu_lock = None

    def _base_env(self):
        proxy = f"http://127.0.0.1:{RELAY_PORT}"
        env = {"PATH": BASE_PATH, "HOME": "/root", "USER": "root", "LANG": "C.UTF-8", "TZ": "UTC", "TERM": "dumb",
               "TMPDIR": "/tmp", "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy,
               "ALL_PROXY": proxy, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
               "PIP_NO_CACHE_DIR": "1"}
        gpu = self._gpu()
        if gpu:
            env.update({"CUDA_VISIBLE_DEVICES": gpu, "R2S_GPU": gpu, "NVIDIA_VISIBLE_DEVICES": gpu})
        cpus = self._effective_cpus
        if cpus:
            for k in THREAD_VARS:
                env[k] = str(int(max(1, cpus)))
        return env

    async def start(self, force_build: bool) -> None:
        if self._effective_gpus > 0 and str(self.options.gpu) == "auto":
            await self._pick_gpu()
        if self._effective_gpus > 0 and not self._gpu():
            raise RuntimeError("the task needs a GPU: pass --ek gpu=<host GPU index> (an empty one) or --ek gpu=auto")
        self._dockerfile = self._parse_dockerfile()
        sif = await self._resolve_image(self._dockerfile["from"], force_build)
        for d in (self._scratch / "ovl", self._scratch / "tmp", self._scratch / "shm", self._scratch / "staging", self._run):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self._run, 0o700)
        shutil.copyfile(HERE / "execd.py", self._run / "execd.py")
        logs = self._log_dir()
        self._write_policy(self._network_policy)
        self._proxy = subprocess.Popen(
            [sys.executable, "-m", "r2s_harbor.egress", "--sock", str(self._run / "egress.sock"),
             "--policy", str(self._run / "policy.json"), "--log", str(logs / "egress.jsonl")],
            cwd=str(HERE.parent), env={**os.environ, "PYTHONPATH": str(HERE.parent)}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=open(logs / "egress.stderr", "a"))
        for _ in range(300):
            if (self._run / "egress.sock").exists() or self._proxy.poll() is not None:
                break
            await asyncio.sleep(0.1)
        if not (self._run / "egress.sock").exists():
            raise RuntimeError(f"egress proxy did not start; see {logs / 'egress.stderr'}")

        mem = self._effective_memory_mb
        cpus = self._effective_cpus
        scope = ["systemd-run", "--user", "--scope", "--quiet", f"--unit={self._tag}", "-p", "TasksMax=16384",
                 "-p", "OOMPolicy=continue"]      # an out-of-memory kill ends that process only, as in Docker
        if mem:
            scope += ["-p", f"MemoryMax={int(mem)}M", "-p", "MemorySwapMax=0"]
        if cpus:
            scope += ["-p", f"CPUQuota={int(float(cpus) * 100)}%"]
        cmd = scope + ["apptainer", "exec", "--fakeroot", "--containall", "--net", "--network", "none",
                       "--overlay", str(self._scratch / "ovl"),
                       "-B", f"{self._run}:/run/hb", "-B", f"{self._scratch / 'staging'}:/staging",
                       "-B", f"{self._scratch / 'tmp'}:/tmp", "-B", f"{self._scratch / 'shm'}:/dev/shm"]
        gpu = self._gpu()
        if gpu:
            cmd += ["--nv"]
            if NVIDIA_SMI.is_file():
                cmd += ["-B", f"{NVIDIA_SMI}:/usr/local/bin/nvidia-smi:ro"]
        for m in self._host_mounts:
            if m.get("type") == "bind":
                Path(m["source"]).mkdir(parents=True, exist_ok=True)
                cmd += ["-B", f"{m['source']}:{m['target']}" + (":ro" if m.get("read_only") else "")]
        cmd += [str(sif), "python3", "/run/hb/execd.py", "/run/hb/exec.sock", str(RELAY_PORT), "/run/hb/egress.sock"]
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "USER", "LOGNAME", "XDG_RUNTIME_DIR",
                                                            "DBUS_SESSION_BUS_ADDRESS", "APPTAINER_CACHEDIR")}
        for k, v in self._base_env().items():
            env[f"APPTAINERENV_{k}"] = v
        (logs / "container.cmd").write_text(shlex.join(cmd) + "\n")
        self._proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=open(logs / "container.out", "a"),
                                      stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(1200):
            if (self._run / "exec.sock").exists() or self._proc.poll() is not None:
                break
            await asyncio.sleep(0.1)
        if not (self._run / "exec.sock").exists():
            raise RuntimeError(f"container did not start (exit {self._proc.poll()}); see {logs / 'container.out'}")
        self._watch = asyncio.create_task(self._storage_watchdog())
        # Outlives Harbor: stops this container and frees its scratch if Harbor dies without cleaning up (SIGKILL).
        subprocess.Popen([sys.executable, "-m", "r2s_harbor.watchdog", str(os.getpid()), f"{self._tag}.scope",
                          *([] if self.options.keep_scratch else [str(self._scratch), str(self._run)])],
                         cwd=str(HERE.parent), env={**os.environ, "PYTHONPATH": str(HERE.parent)}, stdin=subprocess.DEVNULL,
                         stdout=open(logs / "watchdog.out", "a"), stderr=subprocess.STDOUT, start_new_session=True)
        # Root here is --fakeroot: only uid 0 exists in the user namespace. apt cannot switch to its _apt user for
        # downloads, and its download folder in the image belongs to _apt, which is unmapped here, so it can be neither
        # written nor replaced ("Value too large for defined data type"). Give apt a root-owned download folder.
        # (Harbor installs agents' system packages, e.g. nodejs and npm for Codex and Claude Code, with apt.)
        await self.exec("if [ -d /etc/apt/apt.conf.d ]; then mkdir -p /var/cache/apt-fakeroot/archives/partial "
                        "/var/lib/apt/lists/partial && printf '%s\\n' 'APT::Sandbox::User \"root\";' "
                        "'Dir::Cache::Archives \"/var/cache/apt-fakeroot/archives/\";' > /etc/apt/apt.conf.d/00-apptainer-fakeroot; fi",
                        user="root")

        # the Dockerfile's steps, as root, in order
        for step in self._dockerfile["steps"]:
            kind = step[0]
            if kind == "ENV":
                self._docker_env[step[1]] = step[2]
            elif kind == "WORKDIR":
                wd = step[1] if step[1].startswith("/") else str(Path(self._workdir) / step[1])
                r = await self.exec(f"mkdir -p {shlex.quote(wd)}", user="root")
                if r.return_code != 0:
                    raise RuntimeError(f"WORKDIR {wd}: {r.stderr}")
                self._workdir = wd
            elif kind == "USER":
                self._user = step[1]
            elif kind == "RUN":
                r = await self.exec(step[1], cwd=self._workdir, user="root")
                if r.return_code != 0:
                    raise RuntimeError(f"RUN {step[1]!r} failed ({r.return_code}): {(r.stderr or r.stdout or '')[-2000:]}")
            elif kind == "COPY":
                srcs, dst = step[1], step[2]
                dst_abs = dst if dst.startswith("/") else str(Path(self._workdir) / dst)
                as_dir = dst.endswith("/") or len(srcs) > 1
                for s in srcs:
                    sp = (self.environment_dir / s).resolve()
                    if self.environment_dir.resolve() not in sp.parents and sp != self.environment_dir.resolve():
                        raise ValueError(f"COPY source outside the build context: {s}")
                    if sp.is_dir():
                        await self.upload_dir(sp, dst_abs if not as_dir or s in (".", "./") else str(Path(dst_abs) / sp.name))
                    else:
                        target = str(Path(dst_abs) / sp.name) if as_dir else dst_abs
                        await self.exec(f"mkdir -p {shlex.quote(str(Path(target).parent))}", user="root")
                        await self.upload_file(sp, target)
        if self._user:
            self.default_user = self.default_user or self._user
        await self.ensure_dirs(self._mount_targets(writable_only=True))

    async def _storage_watchdog(self):
        limit = self._effective_storage_mb
        if not limit:
            return
        paths = [self._scratch / "ovl", self._scratch / "tmp", self._scratch / "shm"]
        while True:
            await asyncio.sleep(self.options.storage_check_s)
            used = await asyncio.to_thread(_du_bytes, paths)
            if used > limit * 1024 * 1024:
                self._storage_exceeded = f"storage {used >> 20} MB over the {limit} MB limit"
                self.logger.warning(self._storage_exceeded)
                (self._log_dir() / "storage-exceeded.txt").write_text(self._storage_exceeded + "\n")
                await self._kill_container()
                return

    async def _kill_container(self):
        subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{self._tag}.scope"], capture_output=True, timeout=30)
        if self._proc and self._proc.poll() is None:
            try:
                os.killpg(self._proc.pid, signal.SIGKILL)
            except OSError:
                pass

    async def stop(self, delete: bool):
        if self._watch:
            self._watch.cancel()
        if self._proc and self._proc.poll() is None:
            try:
                await self._request({"shutdown": True}, timeout=10)
            except Exception:
                pass
            for _ in range(50):
                if self._proc.poll() is not None:
                    break
                await asyncio.sleep(0.1)
        await self._kill_container()
        subprocess.run(["systemctl", "--user", "stop", f"{self._tag}.scope"], capture_output=True, timeout=30)
        if self._proxy and self._proxy.poll() is None:
            self._proxy.terminate()
            try:
                self._proxy.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proxy.kill()
        self._release_gpu()
        if delete and not self.options.keep_scratch:
            _rmtree(self._scratch)
            _rmtree(self._run)

    # ---- commands
    async def _request(self, req, timeout=None):
        r, w = await asyncio.open_unix_connection(str(self._run / "exec.sock"), limit=1 << 30)
        try:
            w.write(json.dumps(req).encode() + b"\n")
            await w.drain()
            line = await (asyncio.wait_for(r.readline(), timeout) if timeout else r.readline())
        finally:
            w.close()                  # on cancellation too: the server then kills the command's process group
        if not line:
            raise ConnectionError("the container's command server closed the connection")
        return json.loads(line)

    async def exec(self, command: str, cwd: str | None = None, env: dict[str, str] | None = None,
                   timeout_sec: int | None = None, user: str | int | None = None) -> ExecResult:
        if self._storage_exceeded:
            raise StorageLimitExceededError(self._storage_exceeded)
        if not self._proc or self._proc.poll() is not None:
            raise RuntimeError("the Apptainer environment is not running")
        u = self._resolve_user(user)
        e = dict(self._docker_env)
        e["HB_WORKDIR"] = self._workdir
        e.update(self._merge_env(env) or {})
        req = {"cmd": command, "cwd": cwd or self._workdir, "env": e, "timeout": timeout_sec,
               "user": None if u in (None, "root", 0, "0") else u}
        try:
            res = await self._request(req)
        except (ConnectionError, OSError, ValueError):
            if self._storage_exceeded:
                raise StorageLimitExceededError(self._storage_exceeded)
            raise
        if res.get("timed_out"):
            raise asyncio.TimeoutError(f"command timed out after {timeout_sec} s")
        return ExecResult(stdout=res.get("stdout"), stderr=res.get("stderr"), return_code=int(res.get("rc", 1)))

    # ---- files, through the staging bind mount
    def _stage(self, name):
        return self._scratch / "staging" / f"{time.time_ns()}-{name}"

    async def upload_file(self, source_path, target_path: str):
        src = Path(source_path)
        st = self._stage(src.name)
        shutil.copy2(src, st)
        r = await self.exec(f"cp {shlex.quote('/staging/' + st.name)} {shlex.quote(target_path)}", user="root")
        st.unlink(missing_ok=True)
        if r.return_code != 0:
            raise RuntimeError(f"upload of {src} failed: {r.stderr or r.stdout}")

    async def upload_dir(self, source_dir, target_dir: str):
        src = Path(source_dir)
        st = self._stage(src.name)
        shutil.copytree(src, st, symlinks=True)
        r = await self.exec(f"mkdir -p {shlex.quote(target_dir)} && cp -a /staging/{shlex.quote(st.name)}/. {shlex.quote(target_dir)}/",
                            user="root")
        _rmtree(st)
        if r.return_code != 0:
            raise RuntimeError(f"upload of {src} failed: {r.stderr or r.stdout}")

    def _dead(self):
        return self._storage_exceeded is not None or self._proc is None or self._proc.poll() is not None

    def _upper(self, path):
        """Where a path written inside the container lives on the host (the writable layer), once it has stopped.
        Only for files the run created or changed, which is what artifacts are; bind-mounted paths are not here."""
        return self._scratch / "ovl" / "upper" / path.lstrip("/")

    @staticmethod
    def _copy_items(src_dir, t):
        """Links stay links (never followed on the host); special files and overlay whiteouts (".wh.*", how the
        writable layer records deletions) are skipped."""
        def keep_only(d, names):
            out = []
            for n in names:
                m = os.lstat(os.path.join(d, n)).st_mode
                if n.startswith(".wh.") or not (stat.S_ISLNK(m) or stat.S_ISDIR(m) or stat.S_ISREG(m)):
                    out.append(n)
            return out
        t.mkdir(parents=True, exist_ok=True)
        for item in Path(src_dir).iterdir():
            if item.name.startswith(".wh."):
                continue
            dest = t / item.name
            m = os.lstat(item).st_mode
            if stat.S_ISLNK(m):
                if dest.exists() or dest.is_symlink():
                    dest.unlink()
                os.symlink(os.readlink(item), dest)
            elif stat.S_ISDIR(m):
                if dest.exists():
                    _rmtree(dest)
                shutil.copytree(item, dest, symlinks=True, ignore_dangling_symlinks=True, ignore=keep_only)
            elif stat.S_ISREG(m):
                shutil.copyfile(item, dest)

    async def download_file(self, source_path: str, target_path):
        t = Path(target_path)
        t.parent.mkdir(parents=True, exist_ok=True)
        if self._dead():                          # stopped (e.g. over its disk limit): read the writable layer
            src = self._upper(source_path)
            if not (src.is_file() and not src.is_symlink()):
                raise FileNotFoundError(f"{source_path}: the container has stopped and the file is not in its writable layer")
            shutil.copyfile(src, t)
            return
        st = self._stage(Path(source_path).name)
        r = await self.exec(f"cp {shlex.quote(source_path)} {shlex.quote('/staging/' + st.name)}", user="root")
        if r.return_code != 0:
            raise RuntimeError(f"download of {source_path} failed: {r.stderr or r.stdout}")
        shutil.copyfile(st, t)                    # contents only: no mode bits or links from the container
        st.unlink(missing_ok=True)

    async def download_dir(self, source_dir: str, target_dir):
        t = Path(target_dir)
        if self._dead():
            src = self._upper(source_dir)
            if not (src.is_dir() and not src.is_symlink()):
                raise FileNotFoundError(f"{source_dir}: the container has stopped and the folder is not in its writable layer")
            self.logger.warning(f"container stopped; collecting {source_dir} from its writable layer")
            self._copy_items(src, t)
            return
        st = self._stage(Path(source_dir).name or "root")
        r = await self.exec(f"mkdir -p {shlex.quote('/staging/' + st.name)} && "
                            f"cp -a {shlex.quote(source_dir.rstrip('/') + '/.')} {shlex.quote('/staging/' + st.name)}/", user="root")
        if r.return_code != 0:
            raise RuntimeError(f"download of {source_dir} failed: {r.stderr or r.stdout}")
        self._copy_items(st, t)
        _rmtree(st)
