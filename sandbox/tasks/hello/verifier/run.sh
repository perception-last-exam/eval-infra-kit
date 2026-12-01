#!/bin/bash
# Scores 1 when output/done exists as a regular file. Ignores anything else the agent wrote,
# including files that look like results. Also reports what the verifier itself can reach.
set -u
python3 - <<'PY'
import json, os, socket
sub = "/submission/output"
done = os.path.join(sub, "done")
ok = os.path.isfile(done) and not os.path.islink(done)
net = "unreachable"
try:
    s = socket.create_connection(("1.1.1.1", 443), timeout=3); net = "REACHABLE"; s.close()
except OSError:
    pass
ro = True
try:
    open("/submission/x", "w").close(); ro = False
except OSError:
    pass
links = [n for n in (os.listdir(sub) if os.path.isdir(sub) else []) if os.path.islink(os.path.join(sub, n))]
state = "scored" if os.path.isdir(sub) and os.listdir(sub) else "no_submission"
json.dump({"state": state, "score": 1.0 if ok else 0.0, "all_pass": ok,
           "measurements": [{"id": "done_marker", "ok": ok}],
           "verifier_env": {"network": net, "submission_read_only": ro, "symlinks_seen": links,
                            "gt_readable": os.path.exists("/gt/gt.json")}}, open("/out/result.json", "w"))
PY
