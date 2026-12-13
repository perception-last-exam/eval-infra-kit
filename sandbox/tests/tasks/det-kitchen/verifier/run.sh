#!/bin/bash
# Runs inside the separate networkless verifier container.
# /submission and /gt and /opt/r2s are read-only; writes /out/result.json.
# Never executes submitted Python; Blender runs with --disable-autoexec --factory-startup.
set -u
SUB=/submission/output
if [ ! -f "$SUB/scene.blend" ]; then
  echo '{"state": "no_submission", "score": 0, "why": "output/scene.blend is missing"}' > /out/result.json
  exit 0
fi

cp "$SUB/scene.blend" /tmp/scene.blend
mkdir -p /tmp/extracted

FRAMES="${R2S_VERIFIER_FRAMES:-0,15}"
VIS_FRAMES="${R2S_VERIFIER_VIS_FRAMES:-0,15}"
VIS_STRIDE="${R2S_VERIFIER_VIS_STRIDE:-2}"
MODE="${R2S_VERIFIER_MODE:-}"
EXTRA_ARGS=""
if [ -n "$MODE" ]; then
  EXTRA_ARGS="--binding-mode $MODE"
fi
if [ "${R2S_DISABLE_SHAPE_GATE:-0}" = "1" ]; then
  EXTRA_ARGS="$EXTRA_ARGS --disable-shape-gate"
fi
if [ "${R2S_ALIGN_SILHOUETTE:-1}" = "1" ]; then
  EXTRA_ARGS="$EXTRA_ARGS --align-silhouette"
fi

timeout 180 blender -b --disable-autoexec --factory-startup /tmp/scene.blend \
  --python /opt/r2s/extract.py -- \
  --submission "$SUB" --out /tmp/extracted \
  --frames "$FRAMES" --vis-frames "$VIS_FRAMES" --vis-stride "$VIS_STRIDE" \
  > /tmp/extract.log 2>&1
EC=$?
echo "extract exit: $EC"
tail -10 /tmp/extract.log
if [ "$EC" -ne 0 ] || [ ! -f /tmp/extracted/scene_extracted.json ]; then
  echo '{"state": "scored", "score": 0, "all_pass": false, "why": "blender extraction failed"}' > /out/result.json
  exit 0
fi

python3 /opt/r2s/score.py \
  --extracted /tmp/extracted --gt /gt --submission "$SUB" --out /out/result.json $EXTRA_ARGS
