#!/bin/bash
# One lane of reconstruction runs, one video after another, each in the r2s sandbox.
#
#   ops/recon_lane.sh <job> <agent> <model> <video> [<video> ...]
#   ops/recon_lane.sh gemini4neon antigravity gemini-4-neon-xhigh IMG_6989 IMG_6995
#
# A video is skipped when its trial folder already exists (finished, running, waiting or stopped), so a lane
# can be started again safely and two lanes never run the same video. With RESUME_STOPPED=1 a run that was
# stopped by hand (state "interrupted") is continued in its own conversation instead of skipped. Before each
# start it checks free disk (it waits when there is too little) and, for Antigravity, the weekly quota (it
# stops when that is nearly used up). A run only ever takes a fully empty GPU; it waits for one. If someone
# else starts using that GPU while the run works, the runner stops the run and this lane continues it, in the
# same conversation, when a GPU is empty again.
# Settings (environment): VARIANT=blender, MIN_FREE_GB=22, MAX_DISK_WAIT_S=86400,
# MIN_WEEKLY_PERCENT=10, GPU_WAIT_S=3600 (how long one run waits for an empty GPU before the lane moves on),
# R2S_SKIP_GPUS=3,4 (GPUs to leave alone), DRY_RUN=1 (print, do not start), MAX_TRIES=8 (see below),
# KEEP_SCRATCH=1 (do not prune a finished run's downloaded packages; see ops/recon_prune.py).
# GPU=auto|<index> (see below).
# EFFORT=<level>: the reasoning effort, for agents whose model name does not end in it (Codex: EFFORT=max).
# AGENT_CFG=<json>, TRIAL_CFG=<json>: handed to the runner as --agent-cfg and --cfg when a run is first started
# (a continued run keeps the settings stored in its folder). Used for Claude Code: extra flags, a longer time cap.
set -u
OPS="$(cd "$(dirname "$0")" && pwd)"
# The sandbox folder these runs live in: $R2S_HOME, or ../sandbox next to this folder.
cd "${R2S_HOME:-$OPS/../sandbox}" || exit 2
[ $# -ge 4 ] || { sed -n '2,10p' "$0"; exit 2; }
JOB=$1; AGENT=$2; MODEL=$3; shift 3
# The effort is EFFORT, or the end of a model name that carries it (gemini-4-neon-xhigh); anything else is refused.
EFFORT=${EFFORT:-${MODEL##*-}}
case "$EFFORT" in minimal|low|medium|high|xhigh|max) ;; *) echo "set EFFORT: '$EFFORT' (from $MODEL) is not an effort level"; exit 2;; esac
VARIANT=${VARIANT:-blender}; MIN_FREE_GB=${MIN_FREE_GB:-22}; MIN_WEEKLY_PERCENT=${MIN_WEEKLY_PERCENT:-10}
MAX_DISK_WAIT_S=${MAX_DISK_WAIT_S:-86400}; GPU_WAIT_S=${GPU_WAIT_S:-3600}; MAX_TRIES=${MAX_TRIES:-8}
# GPU=auto (default): only a fully empty GPU, and the run leaves if someone else starts using it. GPU=<index>: that card,
# shared with whoever is on it (Bryan chose this for one batch on 11 Dec 2026, when every card was taken).
GPU=${GPU:-auto}
# How many times the solver has been sent in so far. The runner ends a run for good at 12; being pushed off
# a GPU uses one each time, so a lane stops continuing a run at MAX_TRIES and leaves the rest for a person.
tries() { python3 -c "import json, sys; print(len(json.load(open(sys.argv[1])).get('attempts', [])))" "$1/status.json" 2>/dev/null || echo 0; }
say() { echo "$(date '+%m-%d %H:%M:%S') $*"; }
mkdir -p "jobs/$JOB"
for V in "$@"; do
  T="$V-$VARIANT"; D="jobs/$JOB/$T"; TASK="${TASKS:-tasks}/recon-$V-$VARIANT"
  [ -f "$TASK/task.json" ] || { say "$T: no task folder $TASK; skipping"; continue; }
  MODE=run
  if [ -f "$D/result.json" ]; then
    why=$(python3 -c "import json, sys; print(json.load(open(sys.argv[1])).get('exit_reason', ''))" "$D/result.json" 2>/dev/null)
    if [ -n "${RESUME_STOPPED:-}" ] && { [ "$why" = setup_error ] || [ "$why" = runner_error ]; }; then
      MODE=resume                       # the runner itself failed (e.g. its proxy did not start): continue the trial
    else
      say "$T: finished already; skipping"; continue
    fi
  fi
  if [ "$MODE" = run ] && [ -d "$D" ]; then
    state=$(python3 -c "import json, sys; print(json.load(open(sys.argv[1])).get('state', ''))" "$D/status.json" 2>/dev/null)
    if [ -n "${RESUME_STOPPED:-}" ] && [ "$state" = interrupted ] && [ "$(tries "$D")" -ge "$MAX_TRIES" ]; then
      say "$T: stopped, and the solver has been sent in $(tries "$D") times already (the runner allows 12); not continuing it without Bryan's word"; continue
    elif [ -n "${RESUME_STOPPED:-}" ] && [ "$state" = interrupted ]; then MODE=resume
    else say "$T: its folder exists without a result (state: ${state:-unknown}); not starting a second copy"; continue; fi
  fi
  # One lane per video, also while it waits for a GPU: the lock is held by this lane and by the runner it
  # starts, and the kernel drops it when both are gone.
  exec 9>"jobs/$JOB/.$T.lane-lock"
  if ! flock -n 9; then say "$T: another lane is on it already; skipping"; exec 9>&-; continue; fi
  # A run usually needs 10 to 25 GB while it works (its cap is 100 GB), so do not start one unless that much is free. Space comes back when
  # another run finishes and is pruned, or when someone frees the disk: wait for it instead of giving up.
  waited=0
  while :; do
    free=$(df -BG --output=avail . | tail -1 | tr -dc 0-9)
    [ "$free" -ge "$MIN_FREE_GB" ] && break
    [ $((waited % 1800)) -eq 0 ] && say "$T: only $free GB free on this disk (need $MIN_FREE_GB); waiting for space"
    if [ "$waited" -ge "$MAX_DISK_WAIT_S" ]; then say "$T: still only $free GB free after $((waited / 3600)) h; lane stops"; exit 4; fi
    [ -n "${DRY_RUN:-}" ] && break
    sleep 300; waited=$((waited + 300))
  done
  if [ "$AGENT" = antigravity ]; then
    weekly=$(agy usage --json 2>/dev/null | python3 -c "
import json, sys
try:
    groups = json.load(sys.stdin)['command']['data']['groups']
    print(min(int(100 * b['remaining_fraction']) for g in groups if 'gemini' in g['name'].lower() for b in g['buckets'] if b['window'] == 'weekly'))
except Exception:
    print(-1)")
    if [ "$weekly" -ge 0 ] && [ "$weekly" -lt "$MIN_WEEKLY_PERCENT" ]; then say "weekly Gemini quota is at $weekly% (floor $MIN_WEEKLY_PERCENT%); lane stops before $T"; exit 5; fi
    say "$T: starting ($free GB free, weekly quota $weekly%)"
  else
    say "$T: starting ($free GB free)"
  fi
  if [ "$MODE" = resume ]; then
    CMD=(python3 -m r2s resume "$D" --gpu "$GPU" --gpu-wait "$GPU_WAIT_S"); OUT="jobs/$JOB/$T.resume.out"
  else
    CMD=(python3 -m r2s run --task "$TASK" --agent "$AGENT" --model "$MODEL" --effort "$EFFORT" --job "$JOB" --trial "$T" --gpu "$GPU" --gpu-wait "$GPU_WAIT_S"); OUT="jobs/$JOB/$T.runner.out"
    [ -n "${AGENT_CFG:-}" ] && CMD+=(--agent-cfg "$AGENT_CFG")
    [ -n "${TRIAL_CFG:-}" ] && CMD+=(--cfg "$TRIAL_CFG")
  fi
  if [ -n "${DRY_RUN:-}" ]; then say "would run: ${CMD[*]}"; exec 9>&-; continue; fi
  [ "$MODE" = resume ] && say "$T: continuing the stopped run"
  while :; do
    "${CMD[@]}" >> "$OUT" 2>&1
    say "$T: runner exit $? - $(tail -1 "$OUT" | cut -c1-260)"
    # The runner stops a run by itself when someone else starts using its GPU, and leaves this note.
    # Continue it in the same conversation as soon as a GPU is empty again.
    if [ -f "$D/gpu-vacated" ] && [ ! -f "$D/result.json" ]; then
      rm -f "$D/gpu-vacated"
      if [ "$(tries "$D")" -ge "$MAX_TRIES" ]; then
        say "$T: someone else took its GPU, for the $(tries "$D")th time the solver was sent in (the runner allows 12); not continuing it without Bryan's word"; break
      fi
      say "$T: someone else took its GPU; continuing when a GPU is empty"
      CMD=(python3 -m r2s resume "$D" --gpu "$GPU" --gpu-wait "$GPU_WAIT_S"); OUT="jobs/$JOB/$T.resume.out"
      continue
    fi
    rm -f "$D/gpu-vacated"
    break
  done
  exec 9>&-
  # Downloaded packages and scratch of a run that ended normally are dead weight on a full disk.
  [ -n "${KEEP_SCRATCH:-}" ] || [ ! -d "$D" ] || say "$(python3 "$OPS"/recon_prune.py "$D" 2>&1 | head -1)"
done
say "lane finished"
