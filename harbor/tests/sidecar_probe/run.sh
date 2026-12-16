#!/bin/sh
# Applies Harbor's real sidecar network-policy plus our wrapper in a throwaway network namespace and probes what
# gets through: UDP to Docker's resolver address 127.0.0.11:53, ping to 127.0.0.11 (stands in for any non-loopback
# host), ping and TCP on loopback. Needs root in its own network namespace, nft, python3 and awk. /t must hold:
# nft (+ lib/ for its libraries if missing), harbor-network-policy (Harbor's bin/network-policy), r2s-network-policy
# (our sidecar/network-policy), probe.py. Examples:
#   apptainer exec --fakeroot --writable-tmpfs --containall --net --network none --bind DIR:/t:ro IMAGE.sif sh /t/run.sh
#   docker run --rm --network none --cap-add NET_ADMIN --cap-add NET_RAW -v DIR:/t:ro IMAGE sh /t/run.sh
# Result on the H100 server, 2026-12-15 (kernel 6.8):
#   baseline    udp 53: ARRIVED  ping 127.0.0.11: REPLY   ping lo: REPLY  tcp lo: connects
#   deny-all    udp 53: blocked  ping 127.0.0.11: blocked ping lo: REPLY  tcp lo: connects
#   harbor-only udp 53: ARRIVED  ping 127.0.0.11: REPLY   (Harbor's deny-all without our table: the hole)
#   allow       udp 53: ARRIVED  ping 127.0.0.11: blocked (DNS stays on: the allow-list needs names resolved)
#   allow-all   everything as baseline
set -u
export LD_LIBRARY_PATH=/t/lib PATH=/t:$PATH R2S_HARBOR_POLICY=/t/harbor-network-policy
ip link set lo up 2>/dev/null
python3 -I /t/probe.py baseline
for m in deny-all allow allow-all; do
  if [ $m = allow ]; then sh /t/r2s-network-policy allow pypi.org >/dev/null; else sh /t/r2s-network-policy $m >/dev/null; fi
  python3 -I /t/probe.py "$m"
  if [ $m = deny-all ]; then nft delete table inet r2s_strict; python3 -I /t/probe.py harbor-only; fi
done
