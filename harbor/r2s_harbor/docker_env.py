"""Harbor's Docker environment with the gaps measured on 2026-12-15 closed, as a plug-in: Harbor's code is not
changed, this subclasses its DockerEnvironment (written against Harbor 0.27.0).

  harbor run ... -e r2s_harbor.docker_env:SaferDockerEnvironment [--ek gpu=auto] [--ek pids_limit=16384]

1. Network. The egress sidecar is Harbor's own image with one more nftables table (sidecar/network-policy): in the
   allow-list and no-network phases outgoing ICMP is dropped, and in no-network DNS too. Harbor's rules let both
   through on purpose; a packet dropped by any table is dropped, so Harbor's table stays as it is. In the allow-list
   phase every DNS query goes to a resolver in the sidecar (gost, sidecar/gost-dns.yaml) that answers only names on
   the allow-list, so DNS can no longer carry data out to an arbitrary domain.
2. Limits. `pids_limit` on the main service (default 16384). The task's `storage_mb`: where Docker can enforce a disk
   quota (overlay2 on xfs with pquota, btrfs, zfs; tested once per host) the writable layer gets `storage_opt` size, a
   hard limit; otherwise it is watched, checked sooner as it nears the limit (between 1 s and `storage_check_s`).
   Harbor's writable bind mounts (log folders) are watched in both cases. Over the limit every process in the
   container is killed, later commands fail with StorageLimitExceededError, and the output can still be collected.
   The same happens, with HostDiskLowError, when the disk under Docker's data or the log folders has under
   `host_free_mb` free. A stop for disk is never the agent's failure (Bryan, 2026-12-15): to_r2s_trial.py marks it as
   not scored. pip keeps no download cache (PIP_NO_CACHE_DIR=1): a second copy of every package, about 6.5 GB in a
   run that installed PyTorch, counted against the limit for nothing.
   At every network-policy switch (start and end of the agent phase, around the verifier) every process except the
   keep-alive is stopped, so nothing the agent left running reaches the collection, the verifier or a wider network.
3. GPU. `--ek gpu=N` (or "N,M") pins those cards; `gpu=auto` waits for cards with no process on them at two looks
   `gpu_quiet_s` apart and holds a lock file per card until the trial stops. Without the option: Harbor's behaviour.
4. Artifacts. `download_dir` streams a tar out of the container and skips, one by one, members that would land
   outside the target (links pointing out, absolute paths, devices, FIFOs), where `docker compose cp` stops at the
   first such link and the files after it are lost.
5. Clean-up. A watchdog process (docker_watchdog.py) removes the trial's containers and networks if the Harbor
   process dies without stopping them.
"""
import asyncio
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

from harbor.constants import MAIN_SERVICE_NAME
from harbor.environments.base import ExecResult
from harbor.environments.docker.docker import DockerEnvironment, DockerOptions, _sanitize_docker_compose_project_name
from harbor.environments.docker.utils import default_docker_platform, ensure_docker_image_built

HERE = Path(__file__).resolve().parent
SIDECAR_DIR = HERE / "sidecar"
SIDECAR_NAME = "harbor-prebuilt:r2s-harbor-egress-sidecar"
LOCK_DIR = Path(os.environ.get("R2S_HARBOR_GPU_LOCK_DIR") or Path.home() / ".cache" / "r2s-harbor" / "gpu-locks")


# Kills every process in the main container except the keep-alive (PID 1, `sh -c "sleep infinity"`, and its child,
# both in session 1) and this command's own session. `kill -9 -1` also killed the keep-alive's `sleep infinity`, so
# PID 1 exited, the container stopped and nothing could be collected (Docker side, 2026-12-15). Each pass first stops
# (SIGSTOP) every target, so none can fork while the others die, then kills them; three passes.
KILL_ALL_BUT_KEEPALIVE = (
    "me=$(cut -d' ' -f6 /proc/self/stat); for pass in 1 2 3; do for sig in STOP KILL; do for d in /proc/[0-9]*; do "
    "s=$(sed 's/.*) //' $d/stat 2>/dev/null | cut -d' ' -f4); "
    "[ -n \"$s\" ] && [ \"$s\" != 1 ] && [ \"$s\" != \"$me\" ] && kill -$sig ${d#/proc/} 2>/dev/null; done; done; done; true"
)
_QUOTA_OK: dict = {}       # engine -> whether `--storage-opt size=` works on this host (tested once per process)


class StorageLimitExceededError(RuntimeError):
    """The trial wrote more than the task's storage_mb. Never the agent's failure: run it again with a larger limit."""


class HostDiskLowError(RuntimeError):
    """The disk under Docker's data (or the trial's log folders) had under host_free_mb free. Ours, not the agent's."""


class SaferDockerOptions(DockerOptions):
    gpu: str | int | None = None     # "N", "N,M" or "auto"; default: Harbor picks (it takes the first card)
    gpu_quiet_s: float = 30          # gpu=auto: a card must be empty at two looks this far apart
    gpu_wait_s: float = 7200         # gpu=auto: give up after this long
    gpu_max_used_mb: int = 500       # gpu=auto: a card using more memory than this is not empty
    pids_limit: int = 16384
    storage_check_s: float = 30      # upper bound; checks come sooner as the limit nears
    storage_quota: str = "auto"      # "auto": a hard quota where Docker supports it; "off": watch only
    host_free_mb: int = 3000         # stop the trial before Docker's disk (or the log folders' disk) has less free
    kill_leftovers: bool = True      # stop the agent's processes at every network-policy switch


# ---------------------------------------------------------------- pieces that need no Docker (unit-tested)

def harden_compose(compose: dict, pids_limit: int | None, gpu_ids: list[str] | None, quota_mb: int | None = None) -> dict:
    """Add pids_limit (and a disk quota) to the main service, turn pip's download cache off, and replace a GPU count
    with the chosen device ids."""
    main = compose.setdefault("services", {}).setdefault(MAIN_SERVICE_NAME, {})
    env = main.get("environment")
    if isinstance(env, list):
        if not any(str(e).split("=", 1)[0] == "PIP_NO_CACHE_DIR" for e in env):
            env.append("PIP_NO_CACHE_DIR=1")
    else:
        main["environment"] = {**(env or {}), "PIP_NO_CACHE_DIR": "1"}
    if pids_limit:
        main["pids_limit"] = int(pids_limit)
    if quota_mb:
        main["storage_opt"] = {"size": f"{int(quota_mb)}M"}
    if gpu_ids:
        res = main.setdefault("deploy", {}).setdefault("resources", {}).setdefault("reservations", {})
        res["devices"] = [{"driver": "nvidia", "device_ids": [str(g) for g in gpu_ids], "capabilities": ["gpu"]}]
    return compose


def extract_tar_stream(fileobj, target: Path) -> tuple[int, list[str]]:
    """Extract a tar stream into target. A member that would land outside it, or is a device or FIFO, is skipped and
    named in the returned list; the rest are still extracted. Returns (members extracted, skipped)."""
    skipped, n = [], 0

    def keep(member, path):
        nonlocal n
        try:
            m = tarfile.data_filter(member, path)
        except tarfile.FilterError as e:
            skipped.append(f"{member.name}: {type(e).__name__}")
            return None
        n += 1
        return m

    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=fileobj, mode="r|") as tf:
        tf.extractall(target, filter=keep)
    return n, skipped


def next_check_s(limit_mb: float, used_mb: float, cap_s: float) -> float:
    """Seconds to the next disk check: assume up to 1 GB/s of writes, between 1 s and cap_s."""
    return min(cap_s, max(1.0, (limit_mb - used_mb) / 1000.0))


def du_mb(paths) -> float:
    total = 0
    for root in paths:
        for dp, _, fns in os.walk(root, onerror=lambda e: None):
            for n in fns:
                try:
                    total += os.lstat(os.path.join(dp, n)).st_blocks * 512
                except OSError:
                    pass
    return total / 2**20


def nvidia_table(smi="nvidia-smi"):
    """{index: (memory_used_mb, n_compute_processes)} from nvidia-smi on the host."""
    q = subprocess.run([smi, "--query-gpu=index,uuid,memory.used", "--format=csv,noheader,nounits"],
                       capture_output=True, text=True, timeout=60, check=True).stdout
    p = subprocess.run([smi, "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader"],
                       capture_output=True, text=True, timeout=60, check=True).stdout
    busy = {}
    for ln in p.splitlines():
        if "," in ln:
            busy[ln.split(",")[0].strip()] = busy.get(ln.split(",")[0].strip(), 0) + 1
    out = {}
    for ln in q.splitlines():
        parts = [x.strip() for x in ln.split(",")]
        if len(parts) == 3:
            out[parts[0]] = (int(float(parts[2])), busy.get(parts[1], 0))
    return out


def empty_gpus(table, max_used_mb):
    return [i for i, (used, nproc) in sorted(table.items(), key=lambda kv: int(kv[0])) if nproc == 0 and used <= max_used_mb]


class GpuLocks:
    """One lock file per card under LOCK_DIR, held with flock for as long as this object keeps it (it is released
    when the process dies, so a killed Harbor never leaves a card locked)."""

    def __init__(self, lock_dir: Path = LOCK_DIR):
        self.dir, self.fds = Path(lock_dir), {}

    def take(self, idx: str) -> bool:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.dir / f"gpu{idx}.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()} {time.strftime('%Y-%m-%dT%H:%M:%S')}\n".encode())
        self.fds[idx] = fd
        return True

    def release(self):
        for fd in self.fds.values():
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            except OSError:
                pass
        self.fds = {}


async def pick_gpus(n, locks: GpuLocks, *, quiet_s, wait_s, max_used_mb, table=nvidia_table, log=None):
    """Wait for n cards that are empty at two looks quiet_s apart and not locked by another trial; lock them."""
    t0 = time.time()
    while True:
        first = set(empty_gpus(await asyncio.to_thread(table), max_used_mb))
        if len(first) >= n:
            await asyncio.sleep(quiet_s)
            both = [i for i in empty_gpus(await asyncio.to_thread(table), max_used_mb) if i in first]
            got = []
            for i in both:
                if len(got) < n and locks.take(i):
                    got.append(i)
            if len(got) == n:
                return got
            locks.release()
        if time.time() - t0 > wait_s:
            raise RuntimeError(f"no {n} empty GPU(s) within {wait_s:.0f} s")
        if log:
            log(f"waiting for {n} empty GPU(s)")
        await asyncio.sleep(max(5.0, quiet_s))


# ---------------------------------------------------------------- the environment

class SaferDockerEnvironment(DockerEnvironment):
    options_model = SaferDockerOptions
    options: SaferDockerOptions

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        o = self.options
        if o.gpu is None:                                   # `harbor job regrade` cannot pass --ek
            o.gpu = os.environ.get("R2S_HARBOR_GPU")
        self._gpu_ids: list[str] | None = None
        self._gpu_locks = GpuLocks()
        self._watchdog = None
        self._storage_task = None
        self._storage_exceeded = None
        self._storage_error = StorageLimitExceededError
        self._quota_mb = None
        self._docker_root = None

    # -- network: Harbor's sidecar image plus our nftables table
    async def _ensure_egress_control_sidecar_image_built(self) -> None:
        await super()._ensure_egress_control_sidecar_image_built()
        base = self._env_vars.egress_control_sidecar_image_name
        self._env_vars.egress_control_sidecar_image_name = await ensure_docker_image_built(
            docker_name=SIDECAR_NAME, docker_build_context=SIDECAR_DIR, dockerfile_path=SIDECAR_DIR / "Dockerfile",
            build_args={"BASE": base}, platform=await default_docker_platform(), logger=self.logger)

    # -- limits and GPU
    async def _quota_supported(self) -> bool:
        """Can this Docker put a size quota on a container's writable layer? Asked once per engine by creating (not
        starting) a container from the sidecar image, the only image certain to exist at this point."""
        key = " ".join(type(self)._engine_cmd())
        if key not in _QUOTA_OK:
            image = getattr(self._env_vars, "egress_control_sidecar_image_name", None)
            ok = False
            if image:
                p = await asyncio.create_subprocess_exec(*type(self)._engine_cmd("create", "--storage-opt", "size=64M", image, "true"),
                                                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                out, err = await p.communicate()
                ok = p.returncode == 0
                if ok:
                    await (await asyncio.create_subprocess_exec(*type(self)._engine_cmd("rm", "-f", out.decode().strip()),
                                                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)).wait()
                else:
                    self.logger.info(f"no disk quota on this Docker ({err.decode().strip()[:200]}); the disk is watched instead")
            _QUOTA_OK[key] = ok
        return _QUOTA_OK[key]

    async def _write_resources_compose_file(self) -> Path:
        path = await super()._write_resources_compose_file()
        c = json.loads(path.read_text())
        main = c.get("services", {}).get(MAIN_SERVICE_NAME, {})
        has_gpu = bool(main.get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices"))
        mb = self._effective_storage_mb
        if mb and self.options.storage_quota == "auto" and await self._quota_supported():
            self._quota_mb = int(mb)
        path.write_text(json.dumps(harden_compose(c, self.options.pids_limit, self._gpu_ids if has_gpu else None,
                                                  self._quota_mb), indent=2))
        return path

    async def _choose_gpus(self):
        g, n = self.options.gpu, self._effective_gpus
        if g in (None, "") or n <= 0:
            return
        if str(g).strip().lower() == "auto":
            o = self.options
            self._gpu_ids = await pick_gpus(n, self._gpu_locks, quiet_s=o.gpu_quiet_s, wait_s=o.gpu_wait_s,
                                            max_used_mb=o.gpu_max_used_mb, log=self.logger.info)
        else:
            ids = [x.strip() for x in str(g).split(",") if x.strip()]
            if len(ids) < n:
                raise ValueError(f"gpu={g!r} names {len(ids)} card(s); the task needs {n}")
            self._gpu_ids = ids[:n]
        self.logger.info(f"GPU(s) for this trial: {','.join(self._gpu_ids)}")

    async def start(self, force_build: bool):
        self._watchdog = subprocess.Popen(
            [sys.executable, "-I", str(HERE / "docker_watchdog.py"), str(os.getpid()),
             _sanitize_docker_compose_project_name(self.session_id), *type(self)._engine_cmd()],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            await self._choose_gpus()
            await super().start(force_build)
        except BaseException:
            self._gpu_locks.release()
            raise
        if self._effective_storage_mb or self.options.host_free_mb:
            self._storage_task = asyncio.create_task(self._watch_storage(int(self._effective_storage_mb or 0)))

    async def stop(self, delete: bool):
        try:
            if self._storage_task:
                self._storage_task.cancel()
            await super().stop(delete)
        finally:
            self._gpu_locks.release()
            if self._watchdog and self._watchdog.poll() is None:
                self._watchdog.terminate()

    # -- storage
    async def _container_id(self, service=MAIN_SERVICE_NAME) -> str:
        r = await self._run_docker_compose_command(["ps", "-q", service])
        cid = (r.stdout or "").strip().splitlines()
        if not cid:
            raise RuntimeError(f"no running container for service {service}")
        return cid[0]

    def _bind_dirs(self):
        return [Path(m["source"]) for m in self._host_mounts if m.get("type") == "bind" and not m.get("read_only")]

    async def _used_mb(self) -> float:
        used = await asyncio.to_thread(du_mb, self._bind_dirs())     # bind mounts: no quota covers them
        if not self._quota_mb:
            cid = await self._container_id()
            p = await asyncio.create_subprocess_exec(*type(self)._engine_cmd("inspect", "--size", "-f", "{{.SizeRw}}", cid),
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await p.communicate()
            used += int(out.decode().strip() or 0) / 2**20
        return used

    async def _host_free_mb(self) -> float | None:
        """Free space on the disk under Docker's data and the trial's log folders; None if it cannot be seen (a remote
        Docker, say)."""
        if self._docker_root is None:
            p = await asyncio.create_subprocess_exec(*type(self)._engine_cmd("info", "-f", "{{.DockerRootDir}}"),
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await p.communicate()
            self._docker_root = out.decode().strip() if p.returncode == 0 else ""
        free = []
        for d in ([Path(self._docker_root)] if self._docker_root else []) + self._bind_dirs():
            try:
                free.append(shutil.disk_usage(d).free / 2**20)
            except OSError:
                pass
        return min(free) if free else None

    async def _stop_for(self, error, why):
        self._storage_exceeded, self._storage_error = why, error
        self.logger.warning(why + ": stopping every process in it")
        await self._compose_exec(KILL_ALL_BUT_KEEPALIVE, service=MAIN_SERVICE_NAME, cwd=None, env=None,
                                 timeout_sec=60, user="root")

    async def _watch_storage(self, limit_mb: int):
        used_mb, floor = 0.0, self.options.host_free_mb
        cap = self.options.storage_check_s
        while self._storage_exceeded is None:
            wait = next_check_s(limit_mb, used_mb, cap) if limit_mb else cap
            free = await self._host_free_mb() if floor else None
            if free is not None:
                wait = min(wait, max(1.0, (free - floor) / 1000.0))
            await asyncio.sleep(wait)
            if limit_mb:
                try:
                    used_mb = await self._used_mb()
                except (RuntimeError, ValueError, OSError):
                    used_mb = 0.0
                if used_mb > limit_mb:
                    what = "its log folders" if self._quota_mb else "the container"
                    await self._stop_for(StorageLimitExceededError, f"{what} wrote {used_mb:,.0f} MB, over storage_mb {limit_mb:,}")
                    return
            free = await self._host_free_mb() if floor else None
            if free is not None and free < floor:
                await self._stop_for(HostDiskLowError, f"the disk under this trial has {free:,.0f} MB free, under "
                                     f"host_free_mb {floor:,}: stopped before it fills (not the agent's doing)")
                return

    # -- leftovers: Harbor switches network policy at the start and end of the agent phase and around the verifier
    async def _apply_network_policy(self, network_policy) -> None:
        if self.options.kill_leftovers and self._storage_exceeded is None:
            try:
                await self._compose_exec(KILL_ALL_BUT_KEEPALIVE, service=MAIN_SERVICE_NAME, cwd=None, env=None,
                                         timeout_sec=120, user="root")
            except Exception as e:                       # never block the switch itself
                self.logger.warning(f"could not stop leftover processes: {e}")
        await super()._apply_network_policy(network_policy)

    async def _compose_exec(self, command, *, service, cwd, env, timeout_sec, user) -> ExecResult:
        # Harbor 0.27.0 passes env as `docker compose exec -e KEY=VALUE` arguments, and on a shared host any user can
        # read another user's command lines (/proc/<pid>/cmdline, no hidepid). That put CLAUDE_CODE_OAUTH_TOKEN and
        # the whole prompt in `ps` for every user of the machine for the length of a Claude Code run (found
        # 2026-12-21). Instead, write env to a private file, copy it into the container with `docker compose cp`
        # (contents never on a command line), source it and delete it before the command runs.
        if not env or service != MAIN_SERVICE_NAME:
            return await super()._compose_exec(command, service=service, cwd=cwd, env=env, timeout_sec=timeout_sec,
                                               user=user)
        import secrets, shlex, tempfile
        name = f"/tmp/.r2s-exec-env-{secrets.token_hex(8)}"
        lines = "".join(f"export {k}={shlex.quote(str(v))}\n" for k, v in env.items())
        fd, host = tempfile.mkstemp(prefix="r2s-exec-env-")          # mkstemp: mode 600, our user only
        try:
            with os.fdopen(fd, "w") as f:
                f.write(lines)
            await self.upload_file(host, name)
        finally:
            os.unlink(host)
        prep = f"chmod 600 {name}"
        if user is not None and str(user) not in ("0", "root"):
            prep += f" && chown {shlex.quote(str(user))} {name}"
        await super()._compose_exec(prep, service=service, cwd=None, env=None, timeout_sec=60, user="root")
        wrapped = f". {name} && rm -f {name} && {{ {command}\n}}"
        return await super()._compose_exec(wrapped, service=service, cwd=cwd, env=None, timeout_sec=timeout_sec,
                                           user=user)

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None) -> ExecResult:
        if self._storage_exceeded:
            raise self._storage_error(self._storage_exceeded)
        r = await super().exec(command, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user)
        if self._storage_exceeded:          # the command was killed by the storage watcher while it ran
            raise self._storage_error(self._storage_exceeded)
        return r

    # -- artifacts
    async def download_dir(self, source_dir: str, target_dir: Path | str):
        cid = await self._container_id()
        cmd = type(self)._engine_cmd("exec", cid, "tar", "-C", source_dir, "-cf", "-", ".")

        def run():
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                n, skipped = extract_tar_stream(p.stdout, Path(target_dir))
            finally:
                p.stdout.close()
                err = p.stderr.read().decode(errors="replace")
                p.wait()
            return n, skipped, p.returncode, err

        n, skipped, rc, err = await asyncio.to_thread(run)
        for s in skipped:
            self.logger.warning(f"artifact member skipped: {s}")
        if rc != 0 and n == 0:
            raise RuntimeError(f"download of {source_dir} failed (tar exit {rc}): {err.strip()[:500]}")


def _self_test_engine():
    """True if a docker CLI is on PATH (used by the tests to skip the live checks)."""
    return shutil.which("docker") is not None
