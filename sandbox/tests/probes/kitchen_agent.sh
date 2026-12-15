#!/bin/bash
set -euo pipefail
mkdir -p /work/output
VARIANT="${R2S_KITCHEN_VARIANT:-oracle}"
blender -b --factory-startup --python /opt/probes/build_kitchen_variant.py -- --variant "$VARIANT" --out /work/output
