# Harbor's own egress sidecar image (passed in as BASE by SaferDockerEnvironment) with network-policy wrapped:
# Harbor's script runs first, unchanged, then one more nftables table is applied (see network-policy), and in the
# allow-list phase a DNS filter (gost-dns.yaml, run by Harbor's own gost binary) answers allow-listed names only.
ARG BASE
FROM ${BASE}
RUN mv /usr/local/bin/network-policy /usr/local/bin/network-policy.harbor
COPY --chmod=755 network-policy /usr/local/bin/network-policy
COPY gost-dns.yaml /opt/r2s/gost-dns.yaml
