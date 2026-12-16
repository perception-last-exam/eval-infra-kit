"""Container back ends. A back end turns a ContainerSpec into a running container and can stop it.

Both are tested (Apptainer 1.5.4; Docker 25.0.3) against the same suite. See ALIGNMENT.md for the differences.
"""
import hashlib
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Mount:
    src: str
    dst: str
    ro: bool = False


@dataclass
class ContainerSpec:
    name: str                       # unique tag, also exported inside as R2S_TRIAL
    image: str                      # path to .sif or sandbox dir (Apptainer); image reference (Docker)
    cmd: list
    mounts: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    workdir: str = "/work"
    home: Mount = None              # host dir mounted as the container home
    network: str = "none"           # "none" (own empty network) or "host"
    gpu: str = ""                   # "" for no GPU, else a GPU index such as "3"
    memory_mb: int = 0
    cpus: float = 0
    pids: int = 0
    scratch: str = ""               # host folder that is NOT mounted into the container (Docker env file)
    env_file: str = ""
    nested_sandbox: bool = False    # the agent starts its own user-namespace sandbox (Codex's bubblewrap)


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def pids_with_tag(tag):
    """Processes of this user whose environment carries R2S_TRIAL=<tag>."""
    needle = f"R2S_TRIAL={tag}".encode()
    found = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            if p.stat().st_uid != os.getuid():
                continue
            if needle in (p / "environ").read_bytes().split(b"\0"):
                found.append(int(p.name))
        except OSError:
            continue
    return found


class Backend:
    name = "base"
    root_unbindable = False

    def available(self):
        raise NotImplementedError

    def image_digest(self, image):
        raise NotImplementedError

    def read_file(self, image, path):
        """The bytes of one file inside the image (e.g. its package locks), or None. Runs only `cat`, no network."""
        return None

    def argv_env(self, spec):
        """Return (argv, environment for the launcher process)."""
        raise NotImplementedError

    def start(self, spec, stdout, stderr):
        argv, env = self.argv_env(spec)
        return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                start_new_session=True)

    def stop(self, proc, spec, grace=8):
        """Stop the container and everything in it. Returns the pids that had to be killed afterwards."""
        if proc.poll() is None:
            for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    proc.wait(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
        return self.reap(spec)

    def reap(self, spec):
        """Kill anything still tagged with this container. Returns what was found."""
        left = pids_with_tag(spec.name)
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if left:
            time.sleep(0.5)
        return left


class ApptainerBackend(Backend):
    name = "apptainer"
    root_unbindable = True      # Apptainer marks the container root unbindable; see incontainer/entry.sh

    def __init__(self, exe="apptainer"):
        self.exe = exe

    def available(self):
        path = shutil.which(self.exe)
        if not path:
            return False, f"{self.exe} not found"
        v = subprocess.run([self.exe, "--version"], capture_output=True, text=True).stdout.strip()
        return True, v

    def read_file(self, image, path):
        try:
            r = subprocess.run([self.exe, "exec", "--containall", "--net", "--network", "none", image, "cat", path],
                               capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout if r.returncode == 0 else None

    def image_digest(self, image):
        p = Path(image)
        if p.is_dir():   # sandbox directory: use the digest of the .sif it was unpacked from
            side = p.with_suffix(".sif.sha256")
            return side.read_text().strip() if side.exists() else "unpacked-unknown"
        side = Path(str(p) + ".sha256")
        if side.exists() and side.stat().st_mtime >= p.stat().st_mtime:
            return side.read_text().strip()
        d = sha256_file(p)
        try:
            side.write_text(d + "\n")
        except OSError:
            pass
        return d

    def argv_env(self, spec):
        a = [self.exe, "exec", "--containall", "--pwd", spec.workdir]
        if spec.network == "none":
            a += ["--net", "--network", "none"]
        if spec.gpu != "":
            # Not --nv: it binds every /dev/nvidiaN of the host. The same driver files, and this GPU's device only
            # (nvbinds.py), so the container sees one card, as index 0, as Docker's --gpus device=N gives it.
            from . import nvbinds
            a += nvbinds.bind_args([spec.gpu])
        if spec.memory_mb:
            a += ["--memory", f"{int(spec.memory_mb)}M"]
        if spec.cpus:
            a += ["--cpus", str(spec.cpus)]
        if spec.pids:
            a += ["--pids-limit", str(int(spec.pids))]
        if spec.home:
            a += ["--home", f"{spec.home.src}:{spec.home.dst}"]
        for m in spec.mounts:
            a += ["--bind", f"{m.src}:{m.dst}" + (":ro" if m.ro else "")]
        a += ["--bind", "/dev/full:/dev/full"]      # bubblewrap (Codex's own sandbox) needs it; --containall leaves it out
        a += [spec.image] + list(spec.cmd)
        # Variables reach the container through APPTAINERENV_*, never through the command line,
        # so secrets do not show up in `ps`.
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "XDG_RUNTIME_DIR",
                                                           "DBUS_SESSION_BUS_ADDRESS", "APPTAINER_CACHEDIR", "APPTAINER_TMPDIR")}
        inner = dict(spec.env)
        inner["R2S_TRIAL"] = spec.name
        # Apptainer passes the host's /etc/localtime through; Docker containers run on UTC. Use UTC here too,
        # so an agent sees the same clock on both back ends (ALIGNMENT.md item 14).
        inner.setdefault("TZ", "UTC")
        if spec.gpu != "":
            inner["R2S_GPU"] = spec.gpu                 # the host GPU index, same name on every back end
            # CUDA_VISIBLE_DEVICES stays unset: the only card in the container is CUDA device 0 (as on Docker)
        for k, v in inner.items():
            env[f"APPTAINERENV_{k}"] = str(v)
        env["R2S_TRIAL"] = spec.name   # tags the launcher too
        return a, env


SECCOMP_NESTED = Path(__file__).resolve().parent.parent / "image" / "seccomp-nested-sandbox.json"


class DockerBackend(Backend):
    """Same contract as ApptainerBackend. Tested on Docker 25.0.3 (rootful); see ALIGNMENT.md."""
    name = "docker"

    def __init__(self, exe="docker"):
        self.exe = exe
        # A loaded "r2s-nested" AppArmor profile (image/apparmor-r2s-nested, needs root to load) is
        # docker-default plus mount; without it, nested-sandbox containers run AppArmor-unconfined.
        self.apparmor_nested = os.environ.get("R2S_APPARMOR_NESTED", "unconfined")

    def available(self):
        path = shutil.which(self.exe)
        if not path:
            return False, f"{self.exe} not found"
        r = subprocess.run([self.exe, "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True)
        return r.returncode == 0, (r.stdout or r.stderr).strip()

    def read_file(self, image, path):
        try:
            r = subprocess.run([self.exe, "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
                                "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                                "--entrypoint", "cat", image, path],
                               capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout if r.returncode == 0 else None

    def image_digest(self, image):
        r = subprocess.run([self.exe, "image", "inspect", "--format", "{{.Id}}", image], capture_output=True, text=True)
        return r.stdout.strip() or "unknown"

    def start(self, spec, stdout, stderr):
        # Secrets must not appear in `docker inspect` output of other users or in `ps`: pass them in an
        # env file (mode 0600) outside every mounted folder, and remove it once the container is up.
        env_file = Path(spec.scratch) / f"{spec.name}.env"
        env_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(env_file, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            for k, v in spec.env.items():
                f.write(f"{k}={v}\n")
        spec.env_file = str(env_file)
        proc = super().start(spec, stdout, stderr)
        for _ in range(100):                                  # wait until docker has read the file
            r = subprocess.run([self.exe, "inspect", "--format", "{{.State.Running}}", spec.name], capture_output=True, text=True)
            if r.stdout.strip() == "true" or proc.poll() is not None:
                break
            time.sleep(0.1)
        env_file.unlink(missing_ok=True)
        return proc

    def argv_env(self, spec):
        env_file = Path(getattr(spec, "env_file", "") or "")
        a = [self.exe, "run", "--rm", "--name", spec.name, "--init",
             "--user", f"{os.getuid()}:{os.getgid()}", "--workdir", spec.workdir,
             "--read-only", "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
             "--network", "none" if spec.network == "none" else "bridge"]
        if spec.nested_sandbox:
            # Docker's default seccomp profile refuses unshare/mount without CAP_SYS_ADMIN, and its default
            # AppArmor profile refuses mount. This profile is the default plus those calls, so bubblewrap can
            # build a user namespace; the container itself still has no capabilities and no-new-privileges.
            a += ["--security-opt", f"seccomp={SECCOMP_NESTED}", "--security-opt", f"apparmor={self.apparmor_nested}"]
        if spec.gpu != "":
            # Enforced by the NVIDIA runtime, unlike Apptainer: the container sees only this GPU, as index 0,
            # so CUDA_VISIBLE_DEVICES stays unset. R2S_GPU carries the host index.
            a += ["--gpus", f"device={spec.gpu}", "-e", f"R2S_GPU={spec.gpu}"]
        if spec.memory_mb:
            a += ["--memory", f"{int(spec.memory_mb)}m", "--memory-swap", f"{int(spec.memory_mb)}m"]
        if spec.cpus:
            a += ["--cpus", str(spec.cpus)]
        if spec.pids:
            a += ["--pids-limit", str(int(spec.pids))]
        if spec.home:
            a += ["-v", f"{spec.home.src}:{spec.home.dst}", "-e", f"HOME={spec.home.dst}"]
        for m in spec.mounts:
            a += ["-v", f"{m.src}:{m.dst}" + (":ro" if m.ro else "")]
        if env_file.name:
            a += ["--env-file", str(env_file)]
        a += ["-e", f"R2S_TRIAL={spec.name}", spec.image] + list(spec.cmd)
        return a, dict(os.environ)

    def stop(self, proc, spec, grace=8):
        subprocess.run([self.exe, "kill", spec.name], capture_output=True)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            proc.kill()
        return self.reap(spec)

    def reap(self, spec):
        # Killing the `docker run` client does not stop the container: the daemon keeps it. Remove by name.
        # The verifier (<tag>-v) and probe (<tag>-p) containers share the trial's tag; remove them too.
        left = []
        for name in (spec.name, spec.name + "-v", spec.name + "-p"):
            r = subprocess.run([self.exe, "rm", "-f", name], capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.strip():
                left.append(name)
        return left


def get_backend(name):
    if name == "apptainer":
        return ApptainerBackend()
    if name == "docker":
        return DockerBackend()
    raise ValueError(f"unknown back end {name}")
