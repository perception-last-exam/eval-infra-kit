#!/usr/bin/env python3
"""Runs INSIDE the container, next to relay.py, for agents whose own sandbox proxy connects out directly
instead of going through HTTPS_PROXY (Antigravity). Two small servers on the container's loopback:

  DNS, UDP 53   answers every name with this gateway's address
  TLS, TCP 443  reads the server name from the TLS hello, asks the host's egress proxy for a tunnel to
                that name (over the unix socket the runner mounted), and pipes the bytes through untouched

So a direct connection to any https host ends up at the same host-side allow-list as everything else: the
egress proxy still decides, still logs, and TLS stays end to end. Plain http (port 80) has no listener.

Usage: gateway.py <unix-socket-path> [address, default 127.0.0.1]
"""
import socket
import struct
import sys
import threading


def dns_server(addr):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 53))
    ip = socket.inet_aton(addr)
    while True:
        try:
            q, peer = s.recvfrom(4096)
            if len(q) < 17:
                continue
            i = 12
            while i < len(q) and q[i] != 0:               # walk the labels of the question name
                i += 1 + q[i]
            end = i + 5                                    # zero byte, type, class
            if end > len(q):
                continue
            qtype = struct.unpack("!H", q[i + 1:i + 3])[0]
            answer = b""
            if qtype == 1:                                 # A; anything else (AAAA, ...) gets an empty answer
                answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + ip
            head = q[:2] + b"\x81\x80" + struct.pack("!HHHH", 1, 1 if answer else 0, 0, 0)
            s.sendto(head + q[12:end] + answer, peer)
        except OSError:
            continue


def server_name(hello):
    """Server name from a TLS ClientHello record, or None."""
    try:
        if hello[0] != 0x16 or hello[5] != 0x01:
            return None
        i = 5 + 4 + 2 + 32
        i += 1 + hello[i]                                  # session id
        i += 2 + struct.unpack("!H", hello[i:i + 2])[0]    # cipher suites
        i += 1 + hello[i]                                  # compression methods
        end = i + 2 + struct.unpack("!H", hello[i:i + 2])[0]
        i += 2
        while i + 4 <= end:
            kind, size = struct.unpack("!HH", hello[i:i + 4])
            if kind == 0:
                n = struct.unpack("!H", hello[i + 7:i + 9])[0]
                return hello[i + 9:i + 9 + n].decode("ascii")
            i += 4 + size
    except (IndexError, struct.error, UnicodeDecodeError):
        pass
    return None


def pump(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client, sock_path):
    up = None
    try:
        client.settimeout(30)
        buf = b""
        while len(buf) < 5 or len(buf) < 5 + struct.unpack("!H", buf[3:5])[0]:
            chunk = client.recv(16384)
            if not chunk or len(buf) > 20000:
                return
            buf += chunk
        name = server_name(buf)
        if not name or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for c in name.lower()):
            return
        up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        up.settimeout(60)
        up.connect(sock_path)
        up.sendall(f"CONNECT {name}:443 HTTP/1.1\r\nHost: {name}:443\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = up.recv(4096)
            if not chunk or len(head) > 16384:
                return
            head += chunk
        if head.split(b"\r\n", 1)[0].split()[1:2] != [b"200"]:
            return                                         # refused by the allow-list, or unreachable
        rest = head.split(b"\r\n\r\n", 1)[1]
        client.settimeout(None)
        up.settimeout(None)
        up.sendall(buf)
        if rest:
            client.sendall(rest)
        t = threading.Thread(target=pump, args=(client, up), daemon=True)
        t.start()
        pump(up, client)
        t.join(timeout=30)
    except (OSError, struct.error):
        pass
    finally:
        for s in (client, up):
            try:
                if s:
                    s.close()
            except OSError:
                pass


def main():
    sock_path = sys.argv[1]
    addr = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
    threading.Thread(target=dns_server, args=(addr,), daemon=True).start()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", 443))
    srv.listen(256)
    while True:
        client, _ = srv.accept()
        threading.Thread(target=handle, args=(client, sock_path), daemon=True).start()


if __name__ == "__main__":
    main()
