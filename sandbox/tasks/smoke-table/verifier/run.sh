#!/bin/bash
# Runs inside the verifier container: no network, /submission and /gt read-only. Writes /out/result.json.
# Nothing the agent wrote is executed. The scene is opened with script auto-execution off.
set -u
SUB=/submission/output
if [ ! -f "$SUB/scene.blend" ]; then
  echo '{"state": "no_submission", "score": 0, "why": "output/scene.blend is missing"}' > /out/result.json
  exit 0
fi
cp "$SUB/scene.blend" /tmp/scene.blend
timeout 300 blender -b --disable-autoexec --factory-startup /tmp/scene.blend --python /verifier/measure.py -- /tmp/measured.json > /tmp/blender.log 2>&1
echo "blender exit: $?"
tail -5 /tmp/blender.log
python3 /verifier/score.py /tmp/measured.json /gt/gt.json "$SUB" /out/result.json
