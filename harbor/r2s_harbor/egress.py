"""Host-side egress proxy for the Apptainer environment (env.py): the container's only way out.

Like r2s's own proxy (sandbox/r2s/egress.py), it listens on a unix socket that is bind-mounted into the container and
every request is logged (JSONL), allowed or not. Unlike it, the policy can change while the container runs, because
Harbor switches network policy between phases (setup, agent, verifier). The policy lives in a JSON file that this
proxy re-reads when it changes:

  {"mode": "public"}                          anything (setup: an installed agent downloads itself, apt over http)
  {"mode": "allowlist", "hosts": [...]}       CONNECT to port 443 of a listed host; plain http to port 80 of one
  {"mode": "no-network"}                      nothing

Hosts: exact names; "*.example.com" or ".example.com" for the domain and its subdomains. IP literals pass only if
listed exactly. Names are resolved here, on the host, so the container needs no DNS.

  python -m r2s_harbor.egress --sock PATH --policy PATH --log PATH
"""
import argparse
import asyncio
import ctypes
import ipaddress
import json
import os
import signal
import time

HEAD_LIMIT = 65536


def host_allowed(host, hosts):
    host = host.lower().rstrip(".").strip("[]")
    for pat in hosts:
        pat = pat.lower().strip()
        if pat.startswith("*."):
            pat = pat[1:]
        if pat.startswith("."):
            if host == pat[1:] or host.endswith(pat):
                return True
        elif host == pat:
            return True
    return False


def is_ip(host):
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


class Policy:
    def __init__(self, path):
        self.path, self.mtime, self.data = path, None, {"mode": "no-network"}

    def get(self):
        try:
            m = os.stat(self.path).st_mtime_ns
            if m != self.mtime:
                with open(self.path) as f:
                    self.data = json.load(f)
                self.mtime = m
        except (OSError, ValueError):
            pass                                  # keep the last good policy (no-network before the first)
        return self.data


class Proxy:
    def __init__(self, policy, log_path):
        self.policy = policy
        self.log = open(log_path, "a", buffering=1)
        self.n = 0

    def record(self, **kw):
        kw["t"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.log.write(json.dumps(kw) + "\n")

    def decide(self, host, port, tunnel):
        p = self.policy.get()
        mode = p.get("mode", "no-network")
        if mode == "public":
            return True, mode, ""
        if mode != "allowlist":
            return False, mode, "no network in this phase"
        hosts = p.get("hosts", [])
        if is_ip(host) and host not in hosts:
            return False, mode, "IP address not on the allow-list"
        if not host_allowed(host, hosts):
            return False, mode, "host not on the allow-list"
        if (tunnel and port != 443) or (not tunnel and port != 80):
            return False, mode, f"port {port} not allowed"
        return True, mode, ""

    async def refuse(self, w, rid, reason, **kw):
        self.record(id=rid, verdict="deny", reason=reason, **kw)
        body = f"harbor-apptainer egress: {reason}\n".encode()
        w.write(f"HTTP/1.1 403 Forbidden\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        try:
            await w.drain()
        except OSError:
            pass
        w.close()

    async def handle(self, r, w):
        self.n += 1
        rid = self.n
        try:
            head = await r.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            w.close()
            return
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            return await self.refuse(w, rid, "bad request line")
        tunnel = method.upper() == "CONNECT"
        if tunnel:
            host, _, port = target.rpartition(":")
            port = int(port) if port.isdigit() else 443
        else:
            if not target.lower().startswith("http://"):
                return await self.refuse(w, rid, "only CONNECT or absolute http:// requests", method=method)
            rest = target[7:]
            hostport, _, path = rest.partition("/")
            host, _, port = hostport.partition(":")
            port = int(port) if port.isdigit() else 80
        host = host.strip("[]")
        ok, mode, why = self.decide(host, port, tunnel)
        if not ok:
            return await self.refuse(w, rid, why, host=host, port=port, mode=mode, method=method)
        try:
            ur, uw = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=30)
        except (OSError, asyncio.TimeoutError) as e:
            self.record(id=rid, verdict="error", host=host, port=port, mode=mode, reason=type(e).__name__)
            w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            w.close()
            return
        if tunnel:
            w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        else:                                    # forward one request in origin form; one host per connection
            keep = [ln for ln in lines[1:] if ln and not ln.lower().startswith(("proxy-connection:", "connection:"))]
            uw.write(f"{method} /{path} {version}\r\n".encode("latin-1") + "\r\n".join(keep + ["Connection: close"]).encode("latin-1") + b"\r\n\r\n")
        counts = {"up": 0, "down": 0}

        async def pipe(src, dst, key):
            try:
                while True:
                    b = await src.read(65536)
                    if not b:
                        break
                    counts[key] += len(b)
                    dst.write(b)
                    await dst.drain()
            except OSError:
                pass
            finally:
                try:
                    dst.write_eof()
                except (OSError, RuntimeError):
                    pass

        t0 = time.time()
        await asyncio.gather(pipe(r, uw, "up"), pipe(ur, w, "down"))
        self.record(id=rid, verdict="allow", host=host, port=port, mode=mode, method=method,
                    up=counts["up"], down=counts["down"], s=round(time.time() - t0, 1))
        for x in (w, uw):
            try:
                x.close()
            except OSError:
                pass


async def serve(sock, proxy):
    if os.path.exists(sock):
        os.unlink(sock)
    os.chdir(os.path.dirname(os.path.abspath(sock)))
    server = await asyncio.start_unix_server(proxy.handle, path=os.path.basename(sock), limit=HEAD_LIMIT)
    os.chmod(sock, 0o600)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(s, stop.set)
    async with server:
        await stop.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sock", required=True)
    ap.add_argument("--policy", required=True)
    ap.add_argument("--log", required=True)
    a = ap.parse_args()
    try:                                          # die with the Harbor process that started us
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
    except OSError:
        pass
    sock, log = os.path.abspath(a.sock), os.path.abspath(a.log)
    proxy = Proxy(Policy(os.path.abspath(a.policy)), log)
    proxy.record(id=0, verdict="start", policy=proxy.policy.get())
    asyncio.run(serve(sock, proxy))


if __name__ == "__main__":
    main()
