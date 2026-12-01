#!/bin/bash
# First call: behaves like an agent that hit its usage limit. Resume: finishes, and checks its earlier work is there.
if [ "$1" = "start" ]; then
  mkdir -p /work/output && echo phase1 > /work/phase1
  echo "ERROR: You've hit your usage limit. Upgrade to Pro or try again at $(date -d '+2 minutes' '+%-I:%M %p')." >&2
  exit 1
fi
[ -f /work/phase1 ] && echo "resumed with earlier work present" > /work/output/done
