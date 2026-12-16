"""Apptainer's --nv, but with only the trial's own GPU in the container.

`apptainer exec --nv` binds every /dev/nvidiaN of the host, so a program that ignores CUDA_VISIBLE_DEVICES can still
open, and use, every card on a shared machine. Masking the other cards' device files is refused by Apptainer
("source and destination must be identical when binding to /dev"). So instead of --nv this binds the same driver
files --nv would (the list in Apptainer's own nvliblist.conf, resolved through `ldconfig -p` as Apptainer does), plus
the shared control devices and the chosen cards only. That is what Docker's `--gpus device=N` gives a container.

  for src, dst in nv_binds(["4"]): argv += ["-B", f"{src}:{dst}:ro"]

Standard library only; used by r2s (backends.py) and the Harbor back end (harbor/r2s_harbor/env.py).
"""
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

LIBDIR = "/.singularity.d/libs"      # on LD_LIBRARY_PATH in every Apptainer container, --nv or not
SHARED_DEVICES = ("/dev/nvidiactl", "/dev/nvidia-uvm", "/dev/nvidia-uvm-tools", "/dev/nvidia-modeset")
CONF_CANDIDATES = ("/etc/apptainer/nvliblist.conf", "/usr/local/etc/apptainer/nvliblist.conf",
                   "/etc/singularity/nvliblist.conf", "/usr/local/etc/singularity/nvliblist.conf")


def nvliblist(path=None):
    """Names from Apptainer's nvliblist.conf: binaries, library name prefixes ("libcuda.so"), absolute data files."""
    for p in ([path] if path else []) + [os.environ.get("R2S_NVLIBLIST", "")] + list(CONF_CANDIDATES):
        if p and Path(p).is_file():
            return [ln.strip() for ln in Path(p).read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    raise FileNotFoundError("Apptainer's nvliblist.conf not found (set R2S_NVLIBLIST)")


def ldconfig_libs(text=None):
    """[(soname, path)] for this machine's architecture, in ldconfig's order of preference."""
    if text is None:
        exe = shutil.which("ldconfig") or "/sbin/ldconfig"
        text = subprocess.run([exe, "-p"], capture_output=True, text=True, timeout=60).stdout
    want = {"x86_64": "x86-64", "aarch64": "AArch64"}.get(platform.machine(), platform.machine())
    out = []
    for ln in text.splitlines():
        m = re.match(r"\s+(\S+) \(([^)]*)\) => (\S+)$", ln)
        if m and want in m.group(2):
            out.append((m.group(1), m.group(3)))
    return out


def device_minors(proc="/proc/driver/nvidia/gpus", smi_text=None):
    """{nvidia-smi index: N of /dev/nvidiaN}. They differ: on the H100 server index 4 is /dev/nvidia6. nvidia-smi
    numbers cards by PCI bus; the driver numbers device files in its own probe order ("Device Minor")."""
    if smi_text is None:
        smi_text = subprocess.run(["nvidia-smi", "--query-gpu=index,pci.bus_id", "--format=csv,noheader"],
                                  capture_output=True, text=True, timeout=60, check=True).stdout
    out = {}
    for ln in smi_text.splitlines():
        if "," not in ln:
            continue
        idx, bus = [x.strip() for x in ln.split(",", 1)]
        dom, rest = bus.split(":", 1)                       # 00000000:84:00.0 -> 0000:84:00.0
        info = Path(proc) / f"{dom[-4:]}:{rest}".lower() / "information"
        m = re.search(r"Device Minor:\s*(\d+)", info.read_text()) if info.is_file() else None
        if not m:
            raise RuntimeError(f"no device minor for GPU {idx} ({info})")
        out[idx] = m.group(1)
    return out


def nv_binds(gpus, conf=None, ldconfig_text=None, dev="/dev", minors=None):
    """[(host path, container path)] for the driver files and the devices of the given host GPU indices (as
    nvidia-smi numbers them) only. Inside, the cards are numbered from 0, as with Docker's --gpus."""
    gpus = [str(g).strip() for g in gpus if str(g).strip() != ""]
    if not gpus or not all(g.isdigit() for g in gpus):
        raise ValueError(f"GPU indices expected, got {gpus!r}")
    minors = device_minors() if minors is None else minors
    libs = ldconfig_libs(ldconfig_text)
    binds, seen = [], set()

    def add(src, dst):
        if dst not in seen:
            seen.add(dst)
            binds.append((src, dst))

    for name in nvliblist(conf):
        if name.startswith("/"):                        # data file (EGL/Vulkan vendor JSON, OptiX cache)
            if Path(name).is_file():
                add(name, name)
        elif ".so" in name:                             # library: every soname starting with it
            for soname, path in libs:
                if soname.startswith(name) and Path(path).exists():
                    add(path, f"{LIBDIR}/{soname}")
        else:                                           # binary
            p = shutil.which(name)
            if p:
                add(p, f"/usr/bin/{name}")
    for d in SHARED_DEVICES:
        d = d.replace("/dev", dev, 1)
        if os.path.exists(d):
            add(d, d.replace(dev, "/dev", 1))
    for g in gpus:
        if g not in minors:
            raise FileNotFoundError(f"no GPU {g} on this machine (nvidia-smi lists {sorted(minors)})")
        d = f"{dev}/nvidia{minors[g]}"
        if not os.path.exists(d):
            raise FileNotFoundError(f"{d} (GPU {g}) does not exist")
        add(d, f"/dev/nvidia{minors[g]}")
    return binds


def bind_args(gpus, **kw):
    """Apptainer arguments: -B src:dst, read-only for driver files; devices as they are (Apptainer binds them so)."""
    a = []
    for src, dst in nv_binds(gpus, **kw):
        a += ["-B", f"{src}:{dst}" + ("" if dst.startswith("/dev/") else ":ro")]
    return a


if __name__ == "__main__":
    import sys
    for s, d in nv_binds(sys.argv[1:] or ["0"]):
        print(s, "->", d)
