#!/bin/bash
# Reports the GPU it was given and whether it can see any other trial's files.
mkdir -p /work/output
touch "/work/marker-$R2S_TRIAL" "/tmp/marker-$R2S_TRIAL" "/home/agent/marker-$R2S_TRIAL" "/dev/shm/marker-$R2S_TRIAL"
sleep 8
python3 - <<'PY'
import glob, json, os
me = os.environ["R2S_TRIAL"]
others = [p for d in ("/work", "/tmp", "/home/agent", "/dev/shm") for p in glob.glob(d + "/marker-*") if not p.endswith("-" + me)]
json.dump({"trial": me, "cvd": os.environ.get("CUDA_VISIBLE_DEVICES", ""), "others_visible": others}, open("/work/output/probe.json", "w"))
PY
echo ok > /work/output/done
