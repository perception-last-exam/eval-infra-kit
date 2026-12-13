#!/bin/bash
# Downloads one large wheel (PyTorch, about 900 MB) through the proxy and reports the speed.
mkdir -p /work/output /tmp/dl
python3 - <<'PY'
import glob, json, os, subprocess, time
t = time.time()
env = dict(os.environ, PIP_USER="0")
p = subprocess.run(["python3", "-m", "pip", "download", "--no-deps", "--quiet", "--dest", "/tmp/dl", "torch==2.5.1"], capture_output=True, text=True, env=env)
secs = time.time() - t
size = sum(os.path.getsize(f) for f in glob.glob("/tmp/dl/*"))
json.dump({"bytes": size, "seconds": round(secs, 1), "mb_per_s": round(size / 1e6 / max(secs, 0.1), 1), "pip_rc": p.returncode,
           "pip_tail": (p.stdout + p.stderr).strip()[-160:]}, open("/work/output/probe.json", "w"))
for f in glob.glob("/tmp/dl/*"):
    os.unlink(f)
PY
echo ok > /work/output/done
