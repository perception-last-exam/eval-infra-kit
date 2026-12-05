#!/bin/bash
# Like limit_then_ok.sh, with Claude Code's message form (an epoch timestamp after a bar).
if [ "$1" = "start" ]; then
  mkdir -p /work/output && echo phase1 > /work/phase1
  echo "Claude AI usage limit reached|$(date -d '2027-01-01 00:00:00' +%s)" >&2
  exit 1
fi
[ -f /work/phase1 ] && echo "resumed with earlier work present" > /work/output/done
