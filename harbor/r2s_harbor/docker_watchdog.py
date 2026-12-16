"""Removes a Harbor trial's containers and networks if the Harbor process dies without stopping them.

  python -I docker_watchdog.py <harbor pid> <compose project> <engine argv...>      (e.g. ... 4242 trial-abc docker)

Started by SaferDockerEnvironment.start() in a session of its own, so it outlives a killed Harbor; stop() ends it.
Every 5 s: if the Harbor process is gone, every container and network labelled with the compose project is
removed, then it exits.
"""
import os
import subprocess
import sys
import time

LABEL = "com.docker.compose.project"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run(argv, timeout=120):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return []


def clean(engine, project):
    flt = ["--filter", f"label={LABEL}={project}"]
    cids = run([*engine, "ps", "-aq", *flt])
    if cids:
        run([*engine, "rm", "-f", *cids], timeout=300)
    nets = run([*engine, "network", "ls", "-q", *flt])
    if nets:
        run([*engine, "network", "rm", *nets])
    return cids, nets


def main(argv):
    pid, project, engine = int(argv[1]), argv[2], argv[3:] or ["docker"]
    every = float(os.environ.get("R2S_HARBOR_WATCHDOG_S", "5"))
    while alive(pid):
        time.sleep(every)
    cids, nets = clean(engine, project)
    print(f"harbor process {pid} gone: removed {len(cids)} container(s), {len(nets)} network(s) of {project}", flush=True)


if __name__ == "__main__":
    main(sys.argv)
