"""Which Python packages a trial ran with, read from the trial folder on the host (nothing is run).

The image carries the shared lock files (image/requirements/*.lock, ALIGNMENT.md item 18). An agent may install
other packages or other versions into its own environments: the user site (~/.local, which shadows the image's
packages), virtual environments, `pip install --target` folders, conda environments. Every `*.dist-info` and
`*.egg-info` folder under the trial's work/ and home/ is one installed package. Written as packages.json; the
result row gets the summary, including every preinstalled package an environment replaced with another version.
"""
import hashlib
import os
import stat
import re
from pathlib import Path

PY_IN_PATH = re.compile(r"python(3\.\d+)")


def canon(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def read_lock(path):
    """name -> version for every `name==version` line of a lock file."""
    out = {}
    for line in Path(path).read_text().splitlines():
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\;]+)", line)
        if m:
            out[canon(m.group(1))] = m.group(2)
    return out


def _meta(dist):
    """(name, version) of one *.dist-info / *.egg-info folder: from its METADATA / PKG-INFO, else from its name.
    These are files the agent could have written: only regular files, opened without following symlinks, and at
    most 64 KB is read."""
    for f in ("METADATA", "PKG-INFO"):
        try:
            fd = os.open(dist / f, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            continue
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                continue
            head = os.read(fd, 65536).decode("utf-8", "replace")
        except OSError:
            continue
        finally:
            os.close(fd)
        name = ver = None
        for i, line in enumerate(head.splitlines()):
            if line.startswith("Name:"):
                name = line[5:].strip()
            elif line.startswith("Version:"):
                ver = line[8:].strip()
            if (name and ver) or i > 40 or not line.strip():
                break
        if name and ver:
            return canon(name), ver
    stem = dist.name.rsplit(".", 1)[0]
    parts = stem.split("-")
    return canon(parts[0]), (parts[1] if len(parts) > 1 else "?")


def scan(trial_dir, locks_dir):
    d = Path(trial_dir)
    locks = {p.stem.replace("-", "_"): p for p in sorted(Path(locks_dir).glob("*.lock"))} if Path(locks_dir).is_dir() else {}
    pins = {k: read_lock(p) for k, p in locks.items()}
    by_python = {"3.12": pins.get("py312", {}), "3.11": pins.get("blender_py311", {})}
    envs = {}
    for top in ("work", "home"):
        root = d / top
        if not root.is_dir():
            continue
        for dp, dn, _ in os.walk(root):
            keep = []
            for x in dn:
                if x.endswith((".dist-info", ".egg-info")) and not os.path.islink(os.path.join(dp, x)):
                    env = Path(dp)
                    rec = envs.setdefault(str(env.relative_to(d)), {"packages": {}})
                    name, ver = _meta(env / x)
                    rec["packages"][name] = ver
                elif x not in ("_vendor", "vendored", "_vendored") and not os.path.islink(os.path.join(dp, x)):
                    keep.append(x)
            dn[:] = keep
    environments, overrides, total = [], [], 0
    for path, rec in sorted(envs.items()):
        m = PY_IN_PATH.search(path)
        py = m.group(1) if m else None
        lock = by_python.get(py, {})
        mine = [f"{n} {lock[n]} -> {v} ({path})" for n, v in sorted(rec["packages"].items()) if n in lock and lock[n] != v]
        overrides += mine
        total += len(rec["packages"])
        environments.append({"path": path, "python": py, "packages": rec["packages"], "overrides": mine})
    return {"locks": {k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in locks.items()},
            "environments": environments,
            "summary": {"environments": len(environments), "packages": total, "overrides": overrides}}
