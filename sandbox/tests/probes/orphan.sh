#!/bin/bash
# Exits at once but leaves a detached writer behind. The writer must die with the container.
mkdir -p /work/output && echo ok > /work/output/done
python3 - <<'PY'
import os, time
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        for fd in (0, 1, 2):
            os.close(fd)
        while True:
            open("/work/heartbeat", "w").write(str(time.time())); time.sleep(0.5)
    os._exit(0)
PY
sleep 1; echo "orphan agent finished"
