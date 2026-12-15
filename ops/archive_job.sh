#!/bin/bash
# Move the bulk of a job's FINISHED trials to another disk as one tar file per trial. (The NFS disk /data2
# takes over a second per small file, so a folder copy of tens of thousands of files would take hours; one
# large file writes at full speed.)
#
# For each finished trial: the WHOLE trial folder goes into <destination>/<job>/<trial>.tar. The archive is
# then read back: its SHA-256 must equal that of the stream that was written, and it must list as many
# entries as the folder holds. Only then are the trial's heavy folders (work, home, tmp, state) removed here.
# Everything else stays in place (artifacts/ with the scene file, manifest, camera and render; logs; result
# and status files), plus a note saying where the full folder is. A trial without a result, or with a runner
# on it, is left alone.
#
#   ops/archive_job.sh <job> <destination root>
#   ops/archive_job.sh gemini4neon /data2/bryanzhou008/3d-moved/eval-sandbox-jobs
#
# Restore one trial completely:  tar -xf <destination>/<job>/<trial>.tar -C jobs/<job>/
# It stops before the destination disk would drop under MIN_DEST_FREE_GB (100) free.
set -u
OPS="$(cd "$(dirname "$0")" && pwd)"
# The sandbox folder these runs live in: $R2S_HOME, or ../sandbox next to this folder.
cd "${R2S_HOME:-$OPS/../sandbox}" || exit 2
[ $# -eq 2 ] || { sed -n '2,17p' "$0"; exit 2; }
JOB=$1; DEST=$2/$JOB; MIN_DEST_FREE_GB=${MIN_DEST_FREE_GB:-100}; HEAVY="work home tmp state"
say() { echo "$(date '+%m-%d %H:%M:%S') $*"; }
mkdir -p "$DEST" || exit 2
for D in jobs/$JOB/*-blender; do
  [ -d "$D" ] && [ ! -L "$D" ] || continue
  T=$(basename "$D")
  [ -f "$D/MOVED-TO-DATA2.txt" ] && continue
  [ -f "$D/result.json" ] || { say "$T: no result yet; left in place"; continue; }
  if pgrep -f "python3 -m r2s (run|resume) .*$JOB.*$T" > /dev/null; then say "$T: a runner is on it; left in place"; continue; fi
  need=$(du -s --block-size=1G "$D" | cut -f1)
  free=$(df -BG --output=avail "$DEST" | tail -1 | tr -dc 0-9)
  if [ $((free - need)) -lt "$MIN_DEST_FREE_GB" ]; then say "$T: the destination would drop under $MIN_DEST_FREE_GB GB free; stopping"; exit 3; fi
  A="$DEST/$T.tar"; ERR="jobs/$JOB/.$T.tar.err"
  n1=$(find "$D" ! -type s | wc -l)
  say "$T: archiving ($need GB, $n1 entries)"
  h1=$(set -o pipefail; tar -cf - -C "jobs/$JOB" "$T" 2> "$ERR" | tee "$A" | sha256sum | cut -d' ' -f1); rc=$?
  warn=$(grep -vc 'socket ignored' "$ERR")
  if [ "$rc" -ne 0 ] || [ "$warn" -ne 0 ]; then say "$T: tar reported a problem (exit $rc, $(head -1 "$ERR")); nothing removed"; continue; fi
  sync "$A"
  h2=$(sha256sum "$A" | cut -d' ' -f1)
  n2=$(tar -tf "$A" | wc -l)
  if [ "$h1" != "$h2" ] || [ "$n1" -ne "$n2" ]; then say "$T: the archive does not match (hash ${h1:0:12} vs ${h2:0:12}, $n1 vs $n2 entries); nothing removed"; continue; fi
  {
    echo "The complete folder of this run was archived on $(date '+%Y-%m-%d %H:%M') to free /local1:"
    echo "  $A"
    echo "  sha256 $h1, $n1 entries, $(stat -c %s "$A") bytes"
    echo "Removed here after the archive was read back and matched: the folders $HEAVY."
    echo "Still here: everything else (artifacts/ with the scene file, manifest, camera and render; logs; result and status files)."
    echo "Restore the complete folder:  tar -xf $A -C $(cd "jobs/$JOB" && pwd)/"
  } > "$D/MOVED-TO-DATA2.txt"
  for h in $HEAVY; do [ -e "$D/$h" ] && rm -rf -- "$D/$h"; done
  rm -f "$ERR"
  say "$T: archived and matched ($n1 entries, sha256 ${h1:0:12}); $(du -s --block-size=1M "$D" | cut -f1) MB kept here; $(df -BG --output=avail . | tail -1 | tr -dc 0-9) GB free here"
done
say "done with $JOB"
