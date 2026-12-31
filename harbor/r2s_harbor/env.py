"""A Harbor environment for Apptainer hosts without Docker, with what our GPU tasks need and Harbor's own Singularity
back end lacks (harbor 0.27.0: no GPU, no network control, no CPU limit, every agent command cut at 600 s).

  PYTHONPATH=<kit>/harbor harbor run -p <task> -a codex -m openai/<model> \
      -e r2s_harbor.env:ApptainerEnvironment --ek gpu=4 --ek auto_mounting=true \
      --ek image_map='r2s-base:0.3.2=/path/r2s-base.sif'

One trial = one container, held open by a small command server inside it (execd.py), so every command shares the
container's limits:
  - root inside (Apptainer --fakeroot: root of a user namespace, which is our own account on the host), as in Harbor
    and Terminal-Bench 4.1, with Docker's default capabilities only (no CAP_SYS_ADMIN, CAP_SYS_PTRACE, CAP_NET_ADMIN...);
    host files invisible (--containall); a writable layer per trial (--overlay, scratch_root);
  - no network: only loopback (--net --network none). The one way out is a host-side proxy (egress.py) whose policy
    follows Harbor's phases: public for setup, the task's allow-list for the agent, nothing for the verifier. The
    policy file is on the host only: nothing in the container can change it;
  - at every policy switch every process the agent started is stopped (execd.py kill_others), so nothing keeps
    running into a wider network phase, artifact collection or the verifier;
  - CPU, memory and task limits on a systemd user scope around the container (Apptainer refuses cgroup limits
    together with --fakeroot); disk (storage_mb): the writable layer and /tmp are folders under scratch_root, checked
    sooner as they near the limit (1 s to storage_check_s), the container stopped when over. With --ek
    storage_mode=image the writable layer, /tmp included, is an ext3 image of that size instead: a full disk is a full
    disk ("No space left on device"), as with Docker's quota, but small files are 6-9x slower to write (fuse2fs): Codex's
    install did not finish within Harbor's 360 s setup limit (4 min 46 s with a folder). The writable layer and /tmp
    are in the trial's folder, on disk, unless scratch_root says otherwise (a scratch_root in /dev/shm is RAM:
    everything written there also counts against the memory limit); /dev/shm inside is RAM. The trial is also
    stopped when the disk under it has under host_free_mb free (HostDiskLowError). A stop for disk is never the
    agent's failure: to_r2s_trial.py marks it as not scored;
  - one GPU (--ek gpu=<index>, or auto): only that card's device file is in the container (nvbinds.py), so the
    container sees one GPU, as index 0, as with Docker's --gpus device=N. R2S_GPU carries the host index.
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
SANDBOX = HERE.parent.parent / "sandbox"
RELAY_PORT = 3128
BASE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Every capability Docker does not give a container's root by default (Docker's default set is chown, dac_override,
# fowner, fsetid, kill, setgid, setuid, setpcap, net_bind_service, net_raw, sys_chroot, mknod, audit_write, setfcap).
DROP_CAPS = ("CAP_AUDIT_CONTROL,CAP_AUDIT_READ,CAP_BLOCK_SUSPEND,CAP_BPF,CAP_CHECKPOINT_RESTORE,CAP_DAC_READ_SEARCH,"
             "CAP_IPC_LOCK,CAP_IPC_OWNER,CAP_LEASE,CAP_LINUX_IMMUTABLE,CAP_MAC_ADMIN,CAP_MAC_OVERRIDE,CAP_NET_ADMIN,"
             "CAP_NET_BROADCAST,CAP_PERFMON,CAP_SYS_ADMIN,CAP_SYS_BOOT,CAP_SYS_MODULE,CAP_SYS_NICE,CAP_SYS_PACCT,"
             "CAP_SYS_PTRACE,CAP_SYS_RAWIO,CAP_SYS_RESOURCE,CAP_SYS_TIME,CAP_SYS_TTY_CONFIG,CAP_SYSLOG,CAP_WAKE_ALARM")
THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_MAX_THREADS",
               "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "RAYON_NUM_THREADS")


class StorageLimitExceededError(RuntimeError):
    """The trial wrote more than the task's storage_mb. A stop for disk is never the agent's failure (Bryan,
    2026-12-15): to_r2s_trial.py marks such a trial as not scored, to be run again with a larger limit."""


class HostDiskLowError(RuntimeError):
    """The disk that holds the trial had under host_free_mb free: stopped before a shared disk fills. Ours, not the
    agent's; run the trial again once there is room."""


class TamperedError(RuntimeError):
    """The container's command socket was replaced: something inside answers in place of execd."""


class ApptainerOptions(EnvironmentOptions):
    image_map: str | None = None        # "ref=/path/a.sif;ref2=/path/b.sif" for Dockerfile FROM lines
    image_cache: str | None = None      # where `apptainer pull` puts .sif files for unmapped FROM images
    gpu: str | int | None = None        # host GPU index for tasks with gpus > 0, or "auto": an EMPTY one, picked as r2s does
    scratch_root: str | None = None     # writable layer and /tmp of each container (default: in the trial's folder, on disk)
    host_free_mb: int = 3000            # stop the trial before the disk holding it has less free than this
    keep_scratch: bool = False
    storage_check_s: int = 30           # upper bound; checks come sooner as a watched folder nears the limit
    storage_mode: str = "watch"         # "watch": a folder, checked by du; "image": a fixed-size ext3 layer (slower)
    kill_leftovers: bool = True         # stop the agent's processes at every network-policy switch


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
        # Sockets, the network policy, GPU locks: small, in RAM. The writable layer and /tmp of the container: on disk,
        # in the trial's own folder, unless scratch_root is given. In RAM (/dev/shm, the default before 2026-12-15)
        # every file the agent wrote also counted against its memory limit, so disk use could end a run.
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
        self._storage_error = StorageLimitExceededError
        self._dockerfile = None
        self._workdir = "/"
        self._docker_env = {}
        self._user = None
        tag = hashlib.sha256(f"{self.session_id}-{self.environment_name}-{id(self)}".encode()).hexdigest()[:12]
        self._tag = f"hb-{tag}"
        self._scratch = (self._scratch_root / self._tag if o.scratch_root else
                         Path(self.trial_paths.trial_dir).resolve() / f"scratch-{self.environment_name or 'main'}")
        self._run = self._scratch_root / "s" / tag[:8]          # short path: unix socket names are limited
        self._ctl = self._scratch_root / "c" / tag[:8]          # host only: the network policy (never mounted)
        self._image = None                                       # the ext3 writable layer, in storage_mode "image"
        self._sock_id = None                                     # (st_dev, st_ino) of exec.sock once execd made it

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
        tmp = self._ctl / "policy.json.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self._ctl / "policy.json")
        self.logger.debug(f"network policy now {data}")
        try:
            with open(self._log_dir() / "network-policy.jsonl", "a") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), **data}) + "\n")
        except OSError:
            pass

    async def _apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        # Harbor switches at the start and end of the agent phase and around the verifier. Stop first, then switch, so
        # no leftover of the agent sees the wider policy (e.g. back to public after the agent's allow-list).
        if self.options.kill_leftovers and not self._dead():
            try:
                res = await self._request({"kill_others": True}, timeout=60)
                rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "before_policy": str(network_policy.network_mode), **res}
                with open(self._log_dir() / "leftovers.jsonl", "a") as f:
                    f.write(json.dumps(rec) + "\n")
                if res.get("killed"):
                    self.logger.warning(f"stopped {res['killed']} leftover process(es) before the policy switch")
            except (OSError, ConnectionError, ValueError, asyncio.TimeoutError) as e:
                self.logger.warning(f"could not stop leftover processes: {e}")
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

    def _gpu_binds(self, gpu):
        sys.path.insert(0, str(SANDBOX))
        from r2s import nvbinds
        return nvbinds.bind_args([gpu])

    async def _make_image(self, mb):
        """A sparse ext3 image of the storage limit plus ext3's own overhead (journal, inodes: ~3 %), usable as root
        under --fakeroot. None if this Apptainer cannot make one (then storage_mode "watch")."""
        img = self._scratch / "ovl.img"
        size = int(mb) + max(64, int(mb) // 30)
        proc = await asyncio.create_subprocess_exec("apptainer", "overlay", "create", "--fakeroot", "--sparse",
                                                    "--size", str(size), str(img), stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            self.logger.warning(f"no ext3 writable layer ({out.decode()[-300:]}); falling back to checking the disk with du")
            return None
        return img

    def _base_env(self):
        proxy = f"http://127.0.0.1:{RELAY_PORT}"
        env = {"PATH": BASE_PATH, "HOME": "/root", "USER": "root", "LANG": "C.UTF-8", "TZ": "UTC", "TERM": "dumb",
               "TMPDIR": "/tmp", "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy,
               "ALL_PROXY": proxy, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
               "PIP_NO_CACHE_DIR": "1"}
        gpu = self._gpu()
        if gpu:
            env["R2S_GPU"] = gpu          # the host index; inside, the only card is CUDA device 0 (as with Docker)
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
        self._sif = sif
        for d in (self._scratch / "ovl", self._scratch / "tmp", self._scratch / "staging", self._run,
                  self._ctl):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self._run, 0o700)
        os.chmod(self._ctl, 0o700)
        if self._effective_storage_mb and self.options.storage_mode == "image":
            self._image = await self._make_image(self._effective_storage_mb)
        shutil.copyfile(HERE / "execd.py", self._run / "execd.py")
        logs = self._log_dir()
        self._write_policy(self._network_policy)
        self._proxy = subprocess.Popen(
            [sys.executable, "-m", "r2s_harbor.egress", "--sock", str(self._run / "egress.sock"),
             "--policy", str(self._ctl / "policy.json"), "--log", str(logs / "egress.jsonl")],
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
                       "--drop-caps", DROP_CAPS,
                       "-B", f"{self._run}:/run/hb", "-B", f"{self._scratch / 'staging'}:/staging"]
        # (no bind for /dev/shm: Apptainer refuses binds into /dev; the container's own /dev/shm is RAM, counted as memory)
        if self._image:           # /tmp lives in the image too (no tmpfs), so it counts against the limit
            cmd += ["--overlay", str(self._image), "--no-mount", "tmp"]
        else:
            cmd += ["--overlay", str(self._scratch / "ovl"), "-B", f"{self._scratch / 'tmp'}:/tmp"]
        gpu = self._gpu()
        if gpu:
            cmd += self._gpu_binds(gpu)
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
        st = os.stat(self._run / "exec.sock")
        self._sock_id = (st.st_dev, st.st_ino)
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

    def _watched_paths(self):
        """Host folders the container writes to that no limit covers: Harbor's writable bind mounts (e.g. /logs/verifier)
        and, without the image, the writable layer and /tmp. /dev/shm is RAM: it counts against MemoryMax."""
        paths = [Path(m["source"]) for m in self._host_mounts if m.get("type") == "bind" and not m.get("read_only")]
        if not self._image:
            paths += [self._scratch / "ovl", self._scratch / "tmp"]
        return paths

    def _free_bytes(self, paths):
        free = []
        for p in paths:
            try:
                free.append(shutil.disk_usage(p).free)
            except OSError:
                pass
        return min(free) if free else None

    async def _stop_for(self, error, why, note):
        self._storage_exceeded, self._storage_error = why, error
        self.logger.warning(why)
        (self._log_dir() / note).write_text(why + "\n")
        await self._kill_container()

    async def _storage_watchdog(self):
        """Stops the container when the trial writes more than storage_mb, or when the disk under it gets nearly full.
        Checks come sooner as either nears (assuming up to 1 GB/s of writes), between 1 s and storage_check_s."""
        limit, floor = self._effective_storage_mb, self.options.host_free_mb
        paths = self._watched_paths()
        disks = paths + [self._scratch]
        if not (limit and paths) and not floor:
            return
        used = 0
        while True:
            wait = float(self.options.storage_check_s)
            if limit and paths:
                wait = min(wait, max(1.0, (limit * 2**20 - used) / 1e9))
            free = self._free_bytes(disks) if floor else None
            if free is not None:
                wait = min(wait, max(1.0, (free - floor * 2**20) / 1e9))
            await asyncio.sleep(wait)
            if limit and paths:
                used = await asyncio.to_thread(_du_bytes, paths)
                if used > limit * 2**20:
                    await self._stop_for(StorageLimitExceededError, f"storage {used >> 20} MB over the {limit} MB limit",
                                         "storage-exceeded.txt")
                    return
            free = self._free_bytes(disks) if floor else None
            if free is not None and free < floor * 2**20:
                await self._stop_for(HostDiskLowError, f"the disk that holds this trial has {free >> 20} MB free, under "
                                     f"host_free_mb {floor}: stopped before it fills (not the agent's doing)",
                                     "host-disk-low.txt")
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
        if self._image and self._image.exists():
            used = self._image.stat().st_blocks * 512 >> 20
            (self._log_dir() / "storage.txt").write_text(
                f"writable layer image: {used} MB allocated, limit {self._effective_storage_mb} MB (+ ext3 overhead)\n")
        await asyncio.to_thread(self._weight_check)
        if delete and not self.options.keep_scratch:
            _rmtree(self._scratch)
            _rmtree(self._run)
            _rmtree(self._ctl)

    def _weight_check(self):
        """Model weights are not allowed: list what looks like them in everything the container wrote, and the model hosts it
        was refused, in env-*/weights.json, before those files are deleted. For a person to read; it changes no reward."""
        dirs = [(n, self._scratch / n) for n in ("ovl", "tmp") if (self._scratch / n).is_dir()]
        if not dirs:
            return
        sys.path.insert(0, str(HERE.parent.parent / "sandbox"))
        from r2s.weights import check
        logs = self._log_dir()
        if self._image:
            self.logger.warning("model weights check: storage_mode=image, so only /tmp and the network log are checked")
        r = check(self.trial_paths.trial_dir, logs / "weights.json", extra=dirs, skip=(self._scratch.name,))
        if r["flagged"] or r.get("error"):
            self.logger.warning(f"model weights check: {r} (see {logs / 'weights.json'})")

    # ---- commands
    async def _request(self, req, timeout=None):
        if self._sock_id is not None:
            try:
                st = os.stat(self._run / "exec.sock")
                same = (st.st_dev, st.st_ino) == self._sock_id
            except OSError:
                same = False
            if not same:
                raise TamperedError("the container's command socket was removed or replaced (something inside the "
                                    "container would answer in place of execd); refusing to send commands")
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
            raise self._storage_error(self._storage_exceeded)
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
                raise self._storage_error(self._storage_exceeded)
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

    async def _copy_out_of_image(self, source, name):
        """The container has stopped: start a throwaway one on the same image, read-only, no network, and copy
        `source` into the staging folder. Returns the staged host path, or None if it is not there."""
        st = self._stage(name)
        cmd = ["apptainer", "exec", "--fakeroot", "--containall", "--net", "--network", "none", "--drop-caps", DROP_CAPS,
               "--overlay", f"{self._image}:ro", "-B", f"{self._scratch / 'staging'}:/staging", str(self._sif),
               "sh", "-c", 'if [ -d "$1" ] && [ ! -L "$1" ]; then mkdir -p "$2" && cp -a "$1/." "$2/"; '
                           'elif [ -f "$1" ] && [ ! -L "$1" ]; then cp "$1" "$2"; else exit 3; fi', "sh",
               source.rstrip("/") or "/", f"/staging/{st.name}"]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            self.logger.warning(f"copy of {source} out of the stopped container's image failed ({proc.returncode}): {out.decode()[-500:]}")
            return None
        return st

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
        if self._dead() and self._image:
            st = await self._copy_out_of_image(source_path, Path(source_path).name)
            if st is None or not st.is_file():
                raise FileNotFoundError(f"{source_path}: the container has stopped and the file is not in its writable layer")
            shutil.copyfile(st, t)
            st.unlink(missing_ok=True)
            return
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
        if self._dead() and self._image:
            self.logger.warning(f"container stopped; collecting {source_dir} from its writable layer image")
            st = await self._copy_out_of_image(source_dir, Path(source_dir).name or "root")
            if st is None or not st.is_dir():
                raise FileNotFoundError(f"{source_dir}: the container has stopped and the folder is not in its writable layer")
            self._copy_items(st, t)
            _rmtree(st)
            return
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
