#!/bin/bash
# Like limit_then_ok.sh, with Claude Code's message form (an epoch timestamp after a bar). The time is UTC, so the
# expected reset is the same whatever time zone the container has (Docker: UTC; Apptainer: the host's).
if [ "$1" = "start" ]; then
  mkdir -p /work/output && echo phase1 > /work/phase1
  echo "Claude AI usage limit reached|$(date -u -d '2027-01-01 00:00:00' +%s)" >&2
  exit 1
fi
[ -f /work/phase1 ] && echo "resumed with earlier work present" > /work/output/done
