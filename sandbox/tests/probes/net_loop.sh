#!/bin/bash
# One HTTPS request a second for 24 s through the proxy; records each status code.
mkdir -p /work/output
for i in $(seq 24); do
  curl -sS -m 3 -o /dev/null -w '%{http_code}\n' https://pypi.org/simple/pip/ 2>/dev/null >> /work/output/net.txt || true
  sleep 1
done
echo ok > /work/output/done
