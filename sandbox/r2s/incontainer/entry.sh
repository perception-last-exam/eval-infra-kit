#!/bin/bash
# Container entry point. Starts the egress relay when the runner mounted a proxy socket, waits until
# it accepts connections, then runs the given command. The relay dies with the container.
if [ -S /run/r2s/egress.sock ]; then
  python3 /opt/r2s/relay.py 3128 /run/r2s/egress.sock >/dev/null 2>&1 &
  for _ in $(seq 100); do
    (exec 3<>/dev/tcp/127.0.0.1/3128) 2>/dev/null && break
    sleep 0.05
  done
fi
if [ -S /run/r2s/meter.sock ]; then
  # API-key runs: the CLI's base URL is http://127.0.0.1:3129; the host-side meter adds the key and counts tokens.
  python3 /opt/r2s/relay.py 3129 /run/r2s/meter.sock >/dev/null 2>&1 &
  for _ in $(seq 100); do
    (exec 3<>/dev/tcp/127.0.0.1/3129) 2>/dev/null && break
    sleep 0.05
  done
fi
if [ -n "${R2S_PRE:-}" ]; then
  # A helper to start before the agent (tests use it for a stub model API inside the container).
  bash -c "$R2S_PRE" >/tmp/r2s-pre.log 2>&1 &
  sleep 1
fi
if [ "${R2S_PRIVATE_MOUNTS:-}" = "1" ]; then
  # Apptainer marks the container root "unbindable", which stops an agent's own bubblewrap sandbox
  # (Codex) from starting. A nested mount namespace with private propagation clears that flag.
  # Same user id inside; no extra rights.
  exec unshare --user --map-user="$(id -u)" --map-group="$(id -g)" --mount --propagation private -- "$@"
fi
exec "$@"
