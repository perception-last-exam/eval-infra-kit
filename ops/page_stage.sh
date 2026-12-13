#!/bin/bash
# Stage every finished run of a job that is not on the page yet: a contact sheet of its render (to look for people before
# publishing) and the page figure via add_run.py. Prints the files to publish. It does not publish.
#   ops/page_stage.sh <job> <slug> <label> <after>
#   ops/page_stage.sh gpt63astra astra63-blender "GPT-6.3 Astra (Max), Blender" input
set -u
OPS="$(cd "$(dirname "$0")" && pwd)"
# The sandbox folder these runs live in: $R2S_HOME, or ../sandbox next to this folder.
cd "${R2S_HOME:-$OPS/../sandbox}" || exit 2
JOB=$1; SLUG=$2; LABEL=$3; AFTER=$4
SITE=/local1/bryanzhou008/3d/scratch-astra-analysis/astra-site-restored
BIN=/local1/bryanzhou008/3d/round2-runs/_bin
mkdir -p "jobs/$JOB/_sheets"
for R in jobs/$JOB/*-blender/result.json; do
  [ -f "$R" ] || continue
  D=$(dirname "$R"); V=$(basename "$D" -blender)
  grep -q "media/$V-$SLUG.mp4" "$SITE/index.html" && continue
  [ -f "$D/artifacts/output/render.mp4" ] || { echo "$V: finished without a render ($(python3 -c "import json,sys; r=json.load(open(sys.argv[1])); print(r.get('exit_reason'), r.get('score'))" "$R")); not staged"; continue; }
  N=$("$BIN/ffprobe" -v error -select_streams v:0 -count_packets -show_entries stream=nb_read_packets -of csv=p=0 "$D/artifacts/output/render.mp4")
  STEP=$(( N / 8 )); [ "$STEP" -lt 1 ] && STEP=1
  "$BIN/ffmpeg" -nostdin -v error -y -i "$D/artifacts/output/render.mp4" -vf "select='not(mod(n\,$STEP))',scale=270:480,tile=8x1" -frames:v 1 -q:v 4 "jobs/$JOB/_sheets/$V.jpg"
  python3 "$SITE/add_run.py" --scene "$V" --trial "$PWD/$D" --slug "$SLUG" --label "$LABEL" --after "$AFTER" | python3 -c "
import json, sys
d = json.load(sys.stdin)
print('%s: staged, %s objects and parts, %s frames, %.1f MB' % (d['scene'], format(d['entities'], ','), d['encoded']['nb_read_packets'], d['mp4_bytes'] / 1e6))"
  echo "  sheet: $PWD/jobs/$JOB/_sheets/$V.jpg"
  python3 -c "import json,sys; r=json.load(open(sys.argv[1])); print('  result:', r.get('exit_reason'), 'score', r.get('score'), 'active %.2f h' % (r.get('active_s', 0) / 3600))" "$R"
done
