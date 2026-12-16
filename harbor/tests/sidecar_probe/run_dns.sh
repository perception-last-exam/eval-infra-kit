#!/bin/sh
# DNS filter check for the allow-list phase (sidecar/gost-dns.yaml + network-policy), in a throwaway network
# namespace. Docker's resolver is imitated: a fake upstream on 127.0.0.11:5300 and Docker's rewrite of
# 127.0.0.11:53 to that port (nat, priority -100). /t must hold: nft (+ lib/), harbor-network-policy (Harbor's
# bin/network-policy), r2s-network-policy (our sidecar/network-policy), gost (Harbor's pinned gost binary),
# gost-dns.yaml, dns_probe.py. Example:
#   apptainer exec --fakeroot --writable-tmpfs --containall --net --network none --bind DIR:/t:ro IMAGE.sif sh /t/run_dns.sh
# Result on the H100 server, 2026-12-15 (kernel 6.8, Harbor's pinned gost image = gost 3.3.0):
#   public       every name answered; all reach the upstream
#   allow pypi.org files.pythonhosted.org
#                those two answered; secret-*.attacker.example, secret-*.pypi.org, the TCP query and the query to
#                the resolver's real port: no address; only the two allowed names reached the upstream
#   allow *.pypi.org   sub-names answered, the bare pypi.org not (gost's wildcard rule, the same as Harbor's proxy)
#   deny-all     every query refused (EPERM) or unanswered; nothing reaches the upstream
#   allow-all    as public
set -u
export LD_LIBRARY_PATH=/t/lib PATH=/t:$PATH R2S_HARBOR_POLICY=/t/harbor-network-policy R2S_DNS_CONF=/t/gost-dns.yaml R2S_GOST=/t/gost
ip link set lo up 2>/dev/null
nft --file - <<'R'
table inet docker_sim {
  chain out { type nat hook output priority -100; policy accept;
    ip daddr 127.0.0.11 udp dport 53 dnat ip to 127.0.0.11:5300
    ip daddr 127.0.0.11 tcp dport 53 dnat ip to 127.0.0.11:5300
  }
}
R
python3 -I /t/dns_probe.py upstream &
sleep 1
python3 -I /t/dns_probe.py query "public (no policy)"
sh /t/r2s-network-policy allow pypi.org files.pythonhosted.org >/dev/null && python3 -I /t/dns_probe.py query "allow pypi.org files.pythonhosted.org"
sh /t/r2s-network-policy allow '*.pypi.org' >/dev/null && python3 -I /t/dns_probe.py query "allow *.pypi.org"
sh /t/r2s-network-policy deny-all >/dev/null && python3 -I /t/dns_probe.py query "deny-all (no network)"
sh /t/r2s-network-policy allow-all >/dev/null && python3 -I /t/dns_probe.py query "allow-all (public again)"
echo "gost DNS log (last lines):"; tail -5 /tmp/r2s-dns.log 2>/dev/null
