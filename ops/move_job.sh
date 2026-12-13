#!/bin/bash
# Move the finished trials of a job to another disk, one trial at a time: copy it, compare every file of the
# copy with the original by checksum, and only then remove the original and leave a symlink in its place, so
# tools that read jobs/<job>/<trial> keep working. A trial without a result, or with a runner on it, stays.
# Small files next to the trial folders (lane logs, contact sheets) stay where they are.
#
#   ops/move_job.sh <job> <destination root>
#   ops/move_job.sh gemini4neon /data2/bryanzhou008/3d-moved/eval-sandbox-jobs
#
# It stops before the destination disk would drop under MIN_DEST_FREE_GB (100) free.
set -u
OPS="$(cd "$(dirname "$0")" && pwd)"
# The sandbox folder these runs live in: $R2S_HOME, or ../sandbox next to this folder.
cd "${R2S_HOME:-$OPS/../sandbox}" || exit 2
[ $# -eq 2 ] || { sed -n '2,9p' "$0"; exit 2; }
JOB=$1; DEST=$2/$JOB; MIN_DEST_FREE_GB=${MIN_DEST_FREE_GB:-100}
say() { echo "$(date '+%m-%d %H:%M:%S') $*"; }
mkdir -p "$DEST" || exit 2
for D in jobs/$JOB/*-blender; do
  [ -L "$D" ] && continue
  [ -d "$D" ] || continue
  T=$(basename "$D")
  [ -f "$D/result.json" ] || { say "$T: no result yet; left in place"; continue; }
  if pgrep -f "python3 -m r2s (run|resume) .*$JOB.*$T" > /dev/null; then say "$T: a runner is on it; left in place"; continue; fi
  need=$(du -s --block-size=1G "$D" | cut -f1)
  free=$(df -BG --output=avail "$DEST" | tail -1 | tr -dc 0-9)
  if [ $((free - need)) -lt "$MIN_DEST_FREE_GB" ]; then say "$T: the destination would drop under $MIN_DEST_FREE_GB GB free; stopping"; exit 3; fi
  say "$T: copying ($need GB)"
  rsync -aH "$D/" "$DEST/$T/" || { say "$T: copy failed; original kept"; continue; }
  # Second pass reads both sides in full: any line that does not start with "." is a file that differs or is missing.
  diffs=$(rsync -aHnc --delete --itemize-changes "$D/" "$DEST/$T/" | grep -vc '^\.')
  n1=$(find "$D" | wc -l); n2=$(find "$DEST/$T" | wc -l)
  b1=$(du -sb --apparent-size "$D" | cut -f1); b2=$(du -sb --apparent-size "$DEST/$T" | cut -f1)
  if [ "$diffs" -ne 0 ] || [ "$n1" -ne "$n2" ]; then say "$T: copy does not match ($diffs differing, $n1 vs $n2 entries); original kept"; continue; fi
  rm -rf -- "$D" && ln -s "$DEST/$T" "$D" || { say "$T: could not replace the original with a link; check by hand"; exit 4; }
  say "$T: moved ($n1 entries, $b1 bytes here, $b2 bytes there, checksums equal); $(df -BG --output=avail . | tail -1 | tr -dc 0-9) GB free here"
done
say "done with $JOB"
