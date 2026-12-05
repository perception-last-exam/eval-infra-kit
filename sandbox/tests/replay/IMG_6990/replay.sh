#!/bin/bash
# Stands in for an agent: copies a stored reconstruction into /work/output.
mkdir -p /work/output && cp -r /opt/probes/output/. /work/output/ && ls /work/output | head -20 && echo "replay finished"
