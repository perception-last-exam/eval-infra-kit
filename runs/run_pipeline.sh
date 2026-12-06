#!/usr/bin/env bash
# usage: run_pipeline.sh <scene_id> <variant> <gpu>
# solver (fresh codex session, only input.mp4 in its folder) -> R2S_JUDGES (default 3) fresh judge sessions per query.
# Codex runs in its workspace-write sandbox (writes only inside its own folder), network on for installs.
# Every session runs in a fresh, randomly named folder under ${R2S_SCRATCH:-~/.cache}/r2s-sessions (mode 300:
# not listable), outside the kit, the runs folder and /tmp, so judge prompts, scene.json, GT and other sessions are
# not next to it. Reads are not blocked (same user); only sandbox/ does that. Copied back: the solver's whole folder
# (output/, work/, its images) to solver/, and everything the judge wrote except submission/ to judge/<q>/k<i>/. A query with a set-of-mark image has it saved next to its
# prompt as judge-prompts/<query>.som.png; the judge gets it as som.png and through `-i`.
set -u
KIT=$(cd "$(dirname "$0")/.." && pwd)
R=${R2S_RUNS:-$KIT/../round2-runs}
K=$KIT/prompts/round2
EXAMPLES=${R2S_EXAMPLES:-$KIT/../registry-demo/_examples}
SCRATCH=${R2S_SCRATCH:-$HOME/.cache}/r2s-sessions
NJ=${R2S_JUDGES:-3}
SCENE=$1; V=$2; GPU=$3
SJ=$(ls $EXAMPLES/*/$SCENE/scene.json)
D=$R/$SCENE/$V; RUN=$D/solver; LOG=$D/logs
mkdir -p $RUN $LOG $SCRATCH && chmod 300 $SCRATCH
W=$(mktemp -d "$SCRATCH/s-XXXXXXXXXX")
cp $R/_videos/$SCENE.mp4 $W/input.mp4
echo $W > $LOG/solver.workdir
python3 $K/prompts.py solver --variant $V --scene $SJ > $LOG/solver-prompt.md
export PATH=$R/_bin:$PATH CUDA_VISIBLE_DEVICES=$GPU
SANDBOX=(-s workspace-write -c sandbox_workspace_write.network_access=true)
date -Is > $LOG/solver.start
( cd $W && timeout 5h codex exec --json --skip-git-repo-check "${SANDBOX[@]}" \
  -m gpt-6.1-sol -c model_reasoning_effort=max -o $LOG/solver.last.md "$(cat $LOG/solver-prompt.md)" \
  < /dev/null > $LOG/solver.jsonl 2> $LOG/solver.stderr ); echo $? > $LOG/solver.exit
date -Is > $LOG/solver.end
cp -a $W/. $RUN/ && rm -rf $W
cp $R/_videos/$SCENE.mp4 $RUN/input.mp4
for QP in $R/$SCENE/judge-prompts/*.md; do
  Q=$(basename $QP .md); QID=${Q%.strict}
  SOM=$R/$SCENE/judge-prompts/$QID.som.png
  cp $QP $LOG/judge-$Q-prompt.md
  rm -rf $D/judge/$Q
  for k in $(seq 1 $NJ); do
    (
      J=$(mktemp -d "$SCRATCH/s-XXXXXXXXXX"); OUT=$D/judge/$Q/k$k; IMG=()
      [ -d $RUN/output ] && cp -a $RUN/output $J/submission && chmod -R a-w $J/submission
      [ -f $SOM ] && cp $SOM $J/som.png && IMG=(-i som.png)
      ( cd $J && timeout 2h codex exec --json --skip-git-repo-check "${SANDBOX[@]}" "${IMG[@]}" \
          -m gpt-6.1-sol -c model_reasoning_effort=max -o $LOG/judge-$Q.k$k.last.md "$(cat $QP)" \
          < /dev/null > $LOG/judge-$Q.k$k.jsonl 2> $LOG/judge-$Q.k$k.stderr ); echo $? > $LOG/judge-$Q.k$k.exit
      mkdir -p $OUT; chmod -R u+w $J; rm -rf $J/submission
      cp -a $J/. $OUT/; rm -rf $J
    ) &
  done
done
wait
date -Is > $LOG/done
