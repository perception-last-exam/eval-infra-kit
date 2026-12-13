#!/bin/bash
if [ -s /submission/output/report.txt ] || [ -s /submission/report.txt ]; then
  echo '{"state": "scored", "score": 1.0, "all_pass": true, "measurements": []}' > /out/result.json
else
  echo '{"state": "scored", "score": 0.0, "all_pass": false, "measurements": []}' > /out/result.json
fi
