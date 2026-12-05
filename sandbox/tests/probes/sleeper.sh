#!/bin/bash
# Never finishes: leaves background children and a partial output, then sleeps.
mkdir -p /work/output && echo partial > /work/output/partial.txt
setsid sleep 3600 &
nohup python3 -c "import time; time.sleep(3600)" >/dev/null 2>&1 &
( while true; do date +%s > /work/heartbeat; sleep 1; done ) &
echo "sleeper started"; sleep 3600
