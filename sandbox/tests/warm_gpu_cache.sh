#!/bin/bash
# Builds image/gpu-cache: Blender's compiled GPU kernels for THIS machine's GPU model and driver.
# Without it, the first CUDA render in every trial spends about 4.5 minutes compiling (measured on an H100).
# Usage: tests/warm_gpu_cache.sh [gpu-index]        (Apptainer; for Docker, run the same Blender commands
# in a container with the two cache folders mounted read-write)
set -euo pipefail
cd "$(dirname "$0")/.."
GPU="${1:-0}"; T="$(mktemp -d "$PWD/jobs/_warm.XXXX")"; mkdir -p "$T/home" "$T/work" "$T/tmp"
cat > "$T/work/r.py" <<'PY'
import bpy, sys
kind = sys.argv[sys.argv.index("--") + 1]
p = bpy.context.preferences.addons["cycles"].preferences
p.compute_device_type = kind; p.get_devices()
for d in p.devices: d.use = (d.type == kind)
s = bpy.context.scene; s.render.engine = "CYCLES"; s.cycles.device = "GPU"; s.cycles.samples = 8
s.render.resolution_x = 96; s.render.resolution_y = 64; s.render.filepath = f"/work/{kind}.png"
bpy.ops.render.render(write_still=True)
PY
for kind in CUDA OPTIX; do
  APPTAINERENV_CUDA_VISIBLE_DEVICES="$GPU" APPTAINERENV_CUDA_CACHE_PATH=/home/agent/.nv/ComputeCache \
  APPTAINERENV_CUDA_CACHE_MAXSIZE=2147483648 APPTAINERENV_OPTIX_CACHE_PATH=/home/agent/.cache/optix \
  apptainer exec --containall --nv --net --network none --home "$T/home:/home/agent" --bind "$T/work:/work" --bind "$T/tmp:/tmp" \
    --pwd /work image/r2s-base.sif blender -b --factory-startup --python /work/r.py -- "$kind" > "$T/$kind.log" 2>&1
  test -f "$T/work/$kind.png" || { echo "$kind render failed; see $T/$kind.log"; exit 1; }
done
rm -rf image/gpu-cache && mkdir -p image/gpu-cache
cp -a "$T/home/.nv/ComputeCache" image/gpu-cache/ComputeCache
cp -a "$T/home/.cache/optix" image/gpu-cache/optix
{ nvidia-smi --query-gpu=driver_version,name --format=csv,noheader | sed -n "$((GPU + 1))p"; echo "image $(cut -c1-12 image/r2s-base.sif.sha256)"; } > image/gpu-cache/BUILT_FOR.txt
rm -rf "$T"; du -sh image/gpu-cache
