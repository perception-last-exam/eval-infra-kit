#!/usr/bin/env python3
"""Runs INSIDE the container. The container has no network of its own; this relay listens on
127.0.0.1:<port> and pipes every connection to the host's egress proxy over a unix socket that
the runner mounted at <sock>. It is the container's only way out.

Usage: relay.py <port> <unix-socket-path>
"""
import socket
import sys
import threading


def pump(src, dst):
    """Copy src -> dst until EOF, then half-close dst so the other direction can finish."""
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
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        upstream.connect(sock_path)
    except OSError:
        client.close()
        return
    t = threading.Thread(target=pump, args=(client, upstream), daemon=True)
    t.start()
    pump(upstream, client)
    t.join(timeout=30)
    for s in (client, upstream):
        try:
            s.close()
        except OSError:
            pass


def main():
    port, sock_path = int(sys.argv[1]), sys.argv[2]
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(256)
    while True:
        client, _ = srv.accept()
        threading.Thread(target=handle, args=(client, sock_path), daemon=True).start()


if __name__ == "__main__":
    main()
