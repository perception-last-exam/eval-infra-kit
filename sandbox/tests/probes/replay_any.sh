#!/bin/bash
# Stands in for an agent: copies a stored reconstruction (mounted at /opt/replay) into /work/output.
mkdir -p /work/output && cp -r /opt/replay/. /work/output/ && echo "replayed $(ls /work/output | wc -l) entries"
