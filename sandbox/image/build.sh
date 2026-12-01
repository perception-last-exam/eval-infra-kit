#!/bin/bash
# Build the base image. Usage: image/build.sh [--sandbox]
set -euo pipefail
cd "$(dirname "$0")"
export APPTAINER_CACHEDIR="${APPTAINER_CACHEDIR:-$PWD/.cache}" APPTAINER_TMPDIR="${APPTAINER_TMPDIR:-/tmp}"
apptainer build --force r2s-base.sif r2s-base.def
sha256sum r2s-base.sif | cut -d' ' -f1 > r2s-base.sif.sha256
if [ "${1:-}" = "--sandbox" ]; then
  rm -rf r2s-base.dir && apptainer build --sandbox r2s-base.dir r2s-base.sif
fi
echo "built: $(cat r2s-base.sif.sha256)"
