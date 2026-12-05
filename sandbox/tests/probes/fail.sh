#!/bin/bash
# Writes an output, then dies like an agent that hit a provider error.
mkdir -p /work/output && echo ok > /work/output/done
echo "fatal: provider returned an error" >&2
exit 2
