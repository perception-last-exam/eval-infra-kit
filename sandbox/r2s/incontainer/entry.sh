#!/bin/bash
# Container entry point. Starts the egress relay when the runner mounted a proxy socket, waits until
# it accepts connections, then runs the given command. The relay dies with the container.

if [ "${R2S_GATEWAY:-}" = "1" ] && [ -S /run/r2s/egress.sock ] && [ -z "${R2S_GW_STAGE:-}" ]; then
  # Some agents (Antigravity) send the traffic of their sandboxed commands through a proxy of their own
  # that connects out directly and ignores HTTPS_PROXY. The container has no network, so those
  # connections would all fail. Stage 1 gives this container a network namespace of its own in which a
  # small gateway (gateway.py) catches direct https connections and hands them to the egress proxy.
  # "Root" here is root of a nested user namespace only: it owns the new, empty network namespace and
  # nothing else, and stage 2 drops back to the normal user before the agent starts.
  export R2S_GW_STAGE=1 R2S_GW_UID="$(id -u)" R2S_GW_GID="$(id -g)"
  exec unshare --user --map-root-user --net --mount --propagation private -- bash /opt/r2s/entry.sh "$@"
fi
if [ "${R2S_GW_STAGE:-}" = "1" ]; then
  # The gateway answers on an ordinary-looking address that exists only on this namespace's loopback.
  # Antigravity's proxy refuses to connect to 127.0.0.1 or private ranges, so a loopback answer would not do.
  # Nothing is routed anywhere: this namespace has no other interface.
  GW="${R2S_GW_ADDR:-11.0.0.1}"
  ip link set lo up
  ip addr add "$GW/32" dev lo
  mount --bind /opt/r2s/resolv.gateway.conf /etc/resolv.conf
  python3 /opt/r2s/gateway.py /run/r2s/egress.sock "$GW" >/dev/null 2>&1 &
  for _ in $(seq 100); do
    (exec 3<>/dev/tcp/127.0.0.1/443) 2>/dev/null && break
    sleep 0.05
  done
  export R2S_GW_STAGE=2
  exec unshare --user --map-user="$R2S_GW_UID" --map-group="$R2S_GW_GID" --mount --propagation private -- bash /opt/r2s/entry.sh "$@"
fi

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
if [ "${R2S_PRIVATE_MOUNTS:-}" = "1" ] && [ "${R2S_GW_STAGE:-}" != "2" ]; then
  # Apptainer marks the container root "unbindable", which stops an agent's own bubblewrap sandbox
  # (Codex) from starting. A nested mount namespace with private propagation clears that flag.
  # Same user id inside; no extra rights. (The gateway stages above have done this already.)
  exec unshare --user --map-user="$(id -u)" --map-group="$(id -g)" --mount --propagation private -- "$@"
fi
exec "$@"
