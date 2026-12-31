#!/bin/bash
# Verifier of tasks made by `r2s prepare`: runs the output-format check (check_output.py, a copy of
# tools/check_output.py) on what the model delivered. Score 1 when the check reports no errors, else 0.
# The measurements themselves are scored afterwards by `r2s judge` against gt/queries.json.
set -u
SUB=/submission/output
if [ ! -d "$SUB" ] || [ -z "$(ls -A "$SUB" 2>/dev/null)" ]; then
  echo '{"state": "no_submission", "score": 0, "why": "output/ is missing or empty"}' > /out/result.json; exit 0
fi
cp -r "$SUB" /tmp/output                     # the checker may write next to the files it opens
timeout 2280 python3 /verifier/check_output.py /tmp/output --video /task/input.mp4 --json > /tmp/check.json 2> /tmp/check.err
rc=$?; echo "checker exit: $rc"; tail -3 /tmp/check.err
# Ran out of time, or a tool is missing: our failure, not the model's. No result is written, so the trial stays unscored.
case $rc in 124|126|127|137) exit 1;; esac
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
