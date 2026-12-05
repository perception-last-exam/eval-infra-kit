#!/bin/bash
# Start: do half, then hang. Resume: finish. Used to test a runner crash and a user abort.
if [ "$1" = "start" ]; then
  mkdir -p /work/output && echo phase1 > /work/phase1 && sleep 3600
fi
[ -f /work/phase1 ] && echo "resumed with earlier work present" > /work/output/done
