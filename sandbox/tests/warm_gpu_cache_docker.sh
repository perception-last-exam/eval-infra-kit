#!/bin/bash
# Builds image/gpu-cache: Blender's compiled GPU kernels for THIS machine's GPU model and driver.
# Without it, the first CUDA render in every trial spends about 4.5 minutes compiling (measured on an H100).
# Usage: tests/warm_gpu_cache_docker.sh [gpu-index]    (Docker version of tests/warm_gpu_cache.sh; image r2s-base:0.1 or $R2S_IMAGE)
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
IMAGE="${R2S_IMAGE:-r2s-base:0.1}"
for kind in CUDA OPTIX; do
  docker run --rm --user "$(id -u):$(id -g)" --read-only --cap-drop ALL --security-opt no-new-privileges --network none \
    --gpus "device=$GPU" -e HOME=/home/agent -e CUDA_CACHE_PATH=/home/agent/.nv/ComputeCache -e CUDA_CACHE_MAXSIZE=2147483648 \
    -e OPTIX_CACHE_PATH=/home/agent/.cache/optix -v "$T/home:/home/agent" -v "$T/work:/work" -v "$T/tmp:/tmp" --workdir /work \
    "$IMAGE" blender -b --factory-startup --python /work/r.py -- "$kind" > "$T/$kind.log" 2>&1
  test -f "$T/work/$kind.png" || { echo "$kind render failed; see $T/$kind.log"; exit 1; }
done
rm -rf image/gpu-cache && mkdir -p image/gpu-cache
cp -a "$T/home/.nv/ComputeCache" image/gpu-cache/ComputeCache
cp -a "$T/home/.cache/optix" image/gpu-cache/optix
{ nvidia-smi --query-gpu=driver_version,name --format=csv,noheader | sed -n "$((GPU + 1))p"; echo "image $(docker image inspect --format "{{.Id}}" "$IMAGE" | cut -c8-19) (docker)"; } > image/gpu-cache/BUILT_FOR.txt
rm -rf "$T"; du -sh image/gpu-cache
