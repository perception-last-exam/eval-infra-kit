#!/bin/bash
# A child tries to take 3 GB. With a 1 GB limit the kernel must kill it; the agent itself survives.
mkdir -p /work/output
python3 -c "
b = bytearray(3 * 1024**3)
for i in range(0, len(b), 4096): b[i] = 1
print('allocated')" > /work/alloc.out 2>&1
echo "{\"child_rc\": $?, \"child_said\": \"$(tr -d '\n' < /work/alloc.out | cut -c1-40)\"}" > /work/output/probe.json
echo ok > /work/output/done
