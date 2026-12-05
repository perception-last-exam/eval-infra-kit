#!/bin/bash
# Starts Codex's own command sandbox 40 times (no model call) and checks what it allows.
# Needs the Codex release mounted at /opt/agents/codex.
mkdir -p /work/output "$CODEX_HOME"
ok=0; bad=0; last=""
for i in $(seq 40); do
  out=$(/opt/agents/codex/bin/codex sandbox -c 'sandbox_mode="workspace-write"' -c sandbox_workspace_write.network_access=true bash -c 'echo fine' 2>&1)
  if [ "$out" = "fine" ]; then ok=$((ok+1)); else bad=$((bad+1)); last=$(echo "$out" | tail -1 | cut -c1-120); fi
done
rules=$(/opt/agents/codex/bin/codex sandbox -c 'sandbox_mode="workspace-write"' -c sandbox_workspace_write.network_access=true \
  -c 'sandbox_workspace_write.writable_roots=["/home/agent"]' bash -c \
  'touch /work/w 2>/dev/null && echo -n "work:yes " || echo -n "work:no "; touch /home/agent/h 2>/dev/null && echo -n "home:yes " || echo -n "home:no "; touch "$CODEX_HOME/x" 2>/dev/null && echo -n "state:yes " || echo -n "state:no "; touch /usr/x 2>/dev/null && echo -n "usr:yes" || echo -n "usr:no"' 2>&1 | tail -1)
python3 - "$ok" "$bad" "$last" "$rules" <<'PY'
import json, sys
json.dump({"starts_ok": int(sys.argv[1]), "starts_failed": int(sys.argv[2]), "last_error": sys.argv[3], "rules": sys.argv[4]}, open("/work/output/probe.json", "w"))
PY
echo ok > /work/output/done
