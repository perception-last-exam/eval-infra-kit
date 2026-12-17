#!/bin/bash
# The reward says only whether the output has the agreed format.
mkdir -p /logs/verifier
python /opt/check_scene.py /work/output > /logs/verifier/format.txt 2>&1 && echo 1 > /logs/verifier/reward.txt || echo 0 > /logs/verifier/reward.txt
cat /logs/verifier/format.txt
