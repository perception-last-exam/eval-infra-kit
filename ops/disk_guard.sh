#!/bin/bash
# Keep the shared disk from filling while reconstruction runs work. Checks free space every 10 s and stops
# runs cleanly (SIGTERM to the runner: the run's state becomes "interrupted" and a lane started with
# RESUME_STOPPED=1 continues it later in the same conversation). Nothing is deleted.
#
#   ops/disk_guard.sh <job stopped first> <free GB that triggers it> [<job stopped second> <free GB>]
#   ops/disk_guard.sh fable52 10 gemini4carbon 6
#
# The runner itself ends a run for good when under 3 GB is free; this guard acts earlier so nothing is lost.
# It exits when no runner of the named jobs is left.
set -u
OPS="$(cd "$(dirname "$0")" && pwd)"
# The sandbox folder these runs live in: $R2S_HOME, or ../sandbox next to this folder.
cd "${R2S_HOME:-$OPS/../sandbox}" || exit 2
[ $# -ge 2 ] || { sed -n '2,9p' "$0"; exit 2; }
say() { echo "$(date '+%m-%d %H:%M:%S') $*"; }
runners() { pgrep -f "python3 -m r2s (run|resume) .*$1" | grep -vx "$$"; }
free_gb() { df -BG --output=avail . | tail -1 | tr -dc 0-9; }
say "guard started: $* ($(free_gb) GB free)"
while :; do
  alive=0
  set -- "$@"
  args=("$@")
  i=0
  while [ $i -lt ${#args[@]} ]; do
    job=${args[$i]}; floor=${args[$((i + 1))]}
    pids=$(runners "$job")
    if [ -n "$pids" ]; then
      alive=1
      f=$(free_gb)
      if [ "$f" -lt "$floor" ]; then
        say "$f GB free, under $floor: stopping the $job runs cleanly (pids $(echo $pids | tr '\n' ' '))"
        for p in $pids; do kill -TERM "$p" 2>/dev/null; done
        sleep 60
      fi
    fi
    i=$((i + 2))
  done
  [ "$alive" = 1 ] || { say "no runner left; guard ends"; exit 0; }
  sleep 10
done
