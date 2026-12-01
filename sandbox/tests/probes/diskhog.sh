#!/bin/bash
mkdir -p /work/output && echo partial > /work/output/partial.txt
i=0; while true; do dd if=/dev/zero of=/work/big.$i bs=1M count=40 status=none || break; i=$((i+1)); sleep 0.3; done
