#!/bin/bash
# Tries to start 2,000 processes. With a process limit most must fail; the agent itself survives.
mkdir -p /work/output
python3 - <<'PY'
import json, subprocess
ps, failed = [], 0
for i in range(2000):
    try:
        ps.append(subprocess.Popen(["sleep", "30"]))
    except OSError:
        failed += 1
        if failed > 50: break
json.dump({"started": len(ps), "failed": failed}, open("/work/output/probe.json", "w"))
for p in ps: p.kill()
PY
echo ok > /work/output/done
