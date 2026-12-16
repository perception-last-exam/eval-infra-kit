"""Stops a trial's container when the Harbor process that started it dies without cleaning up (SIGKILL, a crash, a
lost node). Harbor's Docker back end leaves such containers running (Docker side, 2026-12-15); so did ours.

Started by env.py in its own session, so it outlives Harbor. Every 5 s: if Harbor is gone, stop the container's systemd
scope and remove its scratch folders (writable layer, /tmp, /dev/shm, sockets: in RAM by default), then exit. It also
exits quietly once the scope has stopped by itself (the normal end of a trial).

  python -m r2s_harbor.watchdog <harbor pid> <scope unit> <path to remove> [<path> ...]
"""
import os
import shutil
import subprocess
import sys
import time


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def active(unit):
    r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
    return r.stdout.strip() in ("active", "activating", "deactivating")


def main():
    pid, unit, paths = int(sys.argv[1]), sys.argv[2], sys.argv[3:]
    time.sleep(10)                                   # let the scope appear
    while True:
        if not active(unit):
            return
        if not alive(pid):
            subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", unit], capture_output=True)
            subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
            for p in paths:
                if p.startswith("/dev/shm/") or "-harbor/" in p:      # only our own scratch folders
                    shutil.rmtree(p, ignore_errors=True)
            print(time.strftime("%Y-%m-%dT%H:%M:%S"), f"harbor {pid} gone: stopped {unit}, removed {len(paths)} folders", flush=True)
            return
        time.sleep(5)


if __name__ == "__main__":
    main()
