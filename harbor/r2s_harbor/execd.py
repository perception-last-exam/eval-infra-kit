#!/usr/bin/env python3
"""Runs INSIDE the container: the command server of the Apptainer environment for Harbor (env.py).

Every command Harbor sends (agent install, the agent itself, artifact copies, the verifier) is a child of this process,
so all of them share the container's systemd scope and its CPU, memory and task limits. The host talks to it over a
unix socket on a bind mount: the container has no network of its own, only loopback.

It also runs the egress relay: 127.0.0.1:<port> inside the container is piped to the host's egress proxy socket, the
container's only way out (HTTPS_PROXY points at it).

Protocol, one request per connection: a JSON line {"cmd", "cwd", "env", "timeout", "user"} -> a JSON line
{"stdout", "stderr", "rc", "timed_out"}. stdout and stderr keep their last OUT_CAP bytes each.

  python3 execd.py <exec socket> <relay port> <egress socket>
Standard library only: it must run on any image with python3.
"""
import json
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time

OUT_CAP = 32 << 20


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


def relay_conn(client, sock_path):
    up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        up.connect(sock_path)
    except OSError:
        client.close()
        return
    t = threading.Thread(target=pump, args=(client, up), daemon=True)
    t.start()
    pump(up, client)
    t.join(timeout=30)
    for s in (client, up):
        try:
            s.close()
        except OSError:
            pass


def relay(port, sock_path):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(256)
    while True:
        c, _ = srv.accept()
        threading.Thread(target=relay_conn, args=(c, sock_path), daemon=True).start()


def tail(b):
    return (b[-OUT_CAP:] if len(b) > OUT_CAP else b).decode("utf-8", "replace")


def _client_gone(conn):
    """True once the host closed its end: Harbor cancelled the command (e.g. the agent timeout)."""
    try:
        r, _, _ = select.select([conn], [], [], 0)
        return bool(r) and conn.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def run(req, conn=None):
    cmd = req["cmd"]
    user = req.get("user")
    if user not in (None, "", "root", 0, "0"):
        cmd_argv = ["su", str(user), "-s", "/bin/bash", "-c", cmd]
    else:
        cmd_argv = ["bash", "-c", cmd]
    env = dict(os.environ)
    env.update({k: str(v) for k, v in (req.get("env") or {}).items()})
    cwd = req.get("cwd") or env.get("HB_WORKDIR") or "/"
    if not os.path.isdir(cwd):
        cwd = "/"
    p = subprocess.Popen(cmd_argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, start_new_session=True)
    # Read both pipes in threads; meanwhile watch the timeout and the host's connection. A command whose caller has
    # gone away (Harbor cancelled it, e.g. on the agent timeout) is killed with its whole process group, so an agent
    # cannot keep writing to /work/output while its artifacts are collected.
    bufs = {"out": bytearray(), "err": bytearray()}

    def drain(pipe, key):
        for chunk in iter(lambda: pipe.read(65536), b""):
            b = bufs[key]
            b.extend(chunk)
            if len(b) > 2 * OUT_CAP:
                del b[:len(b) - OUT_CAP]

    ts = [threading.Thread(target=drain, args=(p.stdout, "out"), daemon=True),
          threading.Thread(target=drain, args=(p.stderr, "err"), daemon=True)]
    for t in ts:
        t.start()
    timed_out = cancelled = False
    limit = req.get("timeout")
    t0 = time.time()
    while p.poll() is None:
        try:
            p.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        if limit is not None and time.time() - t0 > limit:
            timed_out = True
        elif conn is not None and _client_gone(conn):
            cancelled = True
        if timed_out or cancelled:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.wait()
            break
    for t in ts:
        t.join(timeout=10)
    return {"stdout": tail(bytes(bufs["out"])), "stderr": tail(bytes(bufs["err"])), "rc": p.returncode,
            "timed_out": timed_out, "cancelled": cancelled}


def handle(conn):
    try:
        f = conn.makefile("rb")
        line = f.readline()
        req = json.loads(line)
        if req.get("shutdown"):
            conn.sendall(b'{"ok": true}\n')
            os._exit(0)
        res = run(req, conn)
    except Exception as e:                       # report, never die
        res = {"stdout": "", "stderr": f"execd: {type(e).__name__}: {e}", "rc": 255, "timed_out": False}
    try:
        conn.sendall(json.dumps(res).encode() + b"\n")
    except OSError:
        pass
    finally:
        conn.close()


def main():
    sock_path, port, egress = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    if port and os.path.exists(egress):
        threading.Thread(target=relay, args=(port, egress), daemon=True).start()
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o600)
    srv.listen(64)
    signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
