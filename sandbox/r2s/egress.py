"""Host-side egress proxy: the only way out of an agent container.

It listens on a unix socket (mounted into the container), speaks HTTP CONNECT, and lets a tunnel
through only when the host name is on the allow-list. Every request is written to a JSONL log,
allowed or not. Plain HTTP is refused.

Run: python -m r2s.egress --sock PATH --log PATH --allow host1,.suffix.com [--ports 443]
"""
import argparse
import asyncio
import ctypes
import ipaddress
import json
import os
import signal
import socket
import time

HEAD_LIMIT = 16384


def host_allowed(host, allow):
    """Exact name, or a pattern starting with '.' that matches the domain and its subdomains."""
    host = host.lower().rstrip(".")
    for pat in allow:
        pat = pat.lower()
        if pat.startswith("."):
            if host == pat[1:] or host.endswith(pat):
                return True
        elif host == pat:
            return True
    return False


def is_ip_literal(host):
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


class Proxy:
    def __init__(self, allow, ports, log_path):
        self.allow, self.ports = allow, ports
        self.log = open(log_path, "a", buffering=1)
        self.n = 0

    def record(self, **kw):
        kw["t"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.log.write(json.dumps(kw) + "\n")

    async def refuse(self, writer, code, reason, rid, **kw):
        self.record(id=rid, verdict="deny", reason=reason, **kw)
        body = f"r2s egress: {reason}\n".encode()
        writer.write(f"HTTP/1.1 {code} Forbidden\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        try:
            await writer.drain()
        except OSError:
            pass
        writer.close()

    async def handle(self, reader, writer):
        self.n += 1
        rid = self.n
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, OSError) as e:
            if not (isinstance(e, asyncio.IncompleteReadError) and not e.partial):   # an empty connection is not a request
                self.record(id=rid, verdict="deny", reason="no valid request head")
            writer.close()
            return
        line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        parts = line.split()
        if len(parts) != 3 or parts[0].upper() != "CONNECT":
            await self.refuse(writer, 403, "only HTTPS (CONNECT) is allowed", rid, request=line[:200])
            return
        target = parts[1]
        host, _, port = target.rpartition(":")
        try:
            port = int(port)
        except ValueError:
            await self.refuse(writer, 400, "bad CONNECT target", rid, request=line[:200])
            return
        host = host.strip("[]")
        if port not in self.ports:
            await self.refuse(writer, 403, f"port {port} is not allowed", rid, host=host, port=port)
            return
        if is_ip_literal(host) or not host_allowed(host, self.allow):
            await self.refuse(writer, 403, f"host {host} is not on the allow-list", rid, host=host, port=port)
            return
        # Resolve here and refuse names that point at private or loopback addresses.
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            await self.refuse(writer, 502, f"cannot resolve {host}: {e}", rid, host=host, port=port)
            return
        addrs = [i[4][0] for i in infos if ipaddress.ip_address(i[4][0]).is_global]
        if not addrs:
            await self.refuse(writer, 403, f"{host} does not resolve to a public address", rid, host=host, port=port)
            return
        up_reader = up_writer = None
        for addr in addrs[:4]:
            try:
                up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(addr, port), timeout=20)
                break
            except (OSError, asyncio.TimeoutError):
                continue
        if up_writer is None:
            await self.refuse(writer, 502, f"cannot connect to {host}", rid, host=host, port=port)
            return
        t0 = time.time()
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        counts = {"up": 0, "down": 0}

        async def pump(src, dst, key):
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    counts[key] += len(data)
                    dst.write(data)
                    await dst.drain()
            except (OSError, asyncio.CancelledError):
                pass
            finally:
                try:
                    dst.write_eof()
                except (OSError, RuntimeError):
                    pass

        try:
            await writer.drain()
            await asyncio.gather(pump(reader, up_writer, "up"), pump(up_reader, writer, "down"))
        except OSError:
            pass
        finally:
            for w in (up_writer, writer):
                try:
                    w.close()
                except OSError:
                    pass
            self.record(id=rid, verdict="allow", host=host, port=port, up=counts["up"], down=counts["down"],
                        ms=int((time.time() - t0) * 1000))


async def serve(sock_path, proxy):
    sock_path = os.path.abspath(sock_path)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    # A unix socket path is limited to 108 bytes, and trial folders can be deeper than that. Bind by file
    # name from inside the folder; the log and every other path here are absolute.
    os.chdir(os.path.dirname(sock_path))
    server = await asyncio.start_unix_server(proxy.handle, path=os.path.basename(sock_path), limit=HEAD_LIMIT)
    os.chmod(sock_path, 0o600)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    async with server:
        await stop.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sock", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--allow", default="")
    ap.add_argument("--ports", default="443")
    a = ap.parse_args()
    try:  # die with the runner
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
    except OSError:
        pass
    allow = [h for h in a.allow.split(",") if h]
    proxy = Proxy(allow, {int(p) for p in a.ports.split(",")}, a.log)
    proxy.record(id=0, verdict="start", allow=allow)
    asyncio.run(serve(a.sock, proxy))


if __name__ == "__main__":
    main()
