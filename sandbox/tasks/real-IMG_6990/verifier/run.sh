#!/bin/bash
# Runs the round-2 output checker on the submission. No ground-truth measurements yet for this scene,
# so the score is 1 when the checker reports no errors and 0 otherwise.
set -u
SUB=/submission/output
if [ ! -d "$SUB" ] || [ -z "$(ls -A "$SUB" 2>/dev/null)" ]; then
  echo '{"state": "no_submission", "score": 0, "why": "output/ is missing or empty"}' > /out/result.json; exit 0
fi
cp -r "$SUB" /tmp/output                     # the checker may write next to the files it opens
timeout 1500 python3 /verifier/check_output.py /tmp/output --video /task/input.mp4 --variant blender --json > /tmp/check.json 2> /tmp/check.err
echo "checker exit: $?"; tail -3 /tmp/check.err
python3 - <<'PY'
import json
try:
    c = json.load(open("/tmp/check.json"))
    errs, warns = c.get("errors", []), c.get("warnings", [])
    out = {"state": "scored", "score": 1.0 if not errs else 0.0, "all_pass": not errs,
           "measurements": [{"id": "output_format_check", "ok": not errs, "errors": errs[:20], "warnings": warns[:20]}],
           "info": c.get("info")}
except Exception as e:
    out = {"state": "scored", "score": 0.0, "all_pass": False,
           "measurements": [{"id": "output_format_check", "ok": False, "why": f"checker gave no readable report ({type(e).__name__})"}]}
json.dump(out, open("/out/result.json", "w"), indent=1)
PY
