#!/bin/bash
# Like limit_claude.sh, but a weekly limit that names the day (Claude Code's form, as seen 2026-12-12), and it
# hits 13 times in a row before the agent can work: more than max_attempts (12). The waits must not use attempts.
n=$(( $(cat /work/limit_count 2>/dev/null || echo 0) + 1 )); echo $n > /work/limit_count
if [ "$n" -le 13 ]; then
  echo "You've hit your Fable limit · resets $(TZ=America/Los_Angeles date -d '+3 days' '+%b %-d'), 2am (America/Los_Angeles). Switch to another model to continue." >&2
  exit 1
fi
mkdir -p /work/output && echo "done after $((n - 1)) limit hits" > /work/output/done
