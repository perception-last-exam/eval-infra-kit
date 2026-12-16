#!/usr/bin/env python3
"""Runs INSIDE the container: the command server of the Apptainer environment for Harbor (env.py).

Every command Harbor sends (agent install, the agent itself, artifact copies, the verifier) is a child of this process,
so all of them share the container's systemd scope and its CPU, memory and task limits. The host talks to it over a
unix socket on a bind mount: the container has no network of its own, only loopback.

It also runs the egress relay: 127.0.0.1:<port> inside the container is piped to the host's egress proxy socket, the
container's only way out (HTTPS_PROXY points at it).

Protocol, one request per connection: a JSON line {"cmd", "cwd", "env", "timeout", "user"} -> a JSON line
{"stdout", "stderr", "rc", "timed_out"}. stdout and stderr keep their last OUT_CAP bytes each.
{"kill_others": true} stops every process this server started, and their children, daemons included: the server is a
"child subreaper", so a process that detaches (setsid, double fork) is re-parented to it, not to PID 1. The host sends
it at every network-policy switch (env.py), so nothing an agent started keeps running into artifact collection or
the verifier, nor into a wider network phase.

  python3 execd.py <exec socket> <relay port> <egress socket>
Standard library only: it must run on any image with python3.
"""
import ctypes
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
PR_SET_DUMPABLE, PR_SET_CHILD_SUBREAPER = 4, 36
_ACTIVE = set()                  # pids of commands whose exit status run() is waiting for
_ACTIVE_LOCK = threading.Lock()


def _prctl(option, value):
    try:
        return ctypes.CDLL(None, use_errno=True).prctl(option, value, 0, 0, 0)
    except (OSError, AttributeError):
        return -1


def _stat(pid):
    """(ppid, state) of a process, or None if it is gone."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            rest = f.read().rsplit(")", 1)[1].split()
        return int(rest[1]), rest[0]
    except (OSError, IndexError, ValueError):
        return None


def descendants(root):
    kids = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            st = _stat(int(d))
            if st:
                kids.setdefault(st[0], []).append((int(d), st[1]))
    out, stack = [], [root]
    while stack:
        for pid, state in kids.get(stack.pop(), []):
            out.append((pid, state))
            stack.append(pid)
    return out


def kill_others():
    """Stop (SIGSTOP, so nothing forks meanwhile), then kill, every descendant; repeat until none is left alive."""
    me, killed = os.getpid(), set()
    for _ in range(20):
        alive = [pid for pid, state in descendants(me) if state not in ("Z", "X")]
        if not alive:
            break
        for sig in (signal.SIGSTOP, signal.SIGKILL):
            for pid in alive:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        killed.update(alive)
        time.sleep(0.05)
    reap()
    left = [pid for pid, state in descendants(me) if state not in ("Z", "X")]
    return {"killed": len(killed), "left": len(left)}


def reap():
    """Collect exit statuses of adopted orphans (never of a command run() is still waiting for)."""
    for pid, state in descendants(os.getpid()):
        st = _stat(pid)
        if st and st[0] == os.getpid() and state == "Z":
            with _ACTIVE_LOCK:
                if pid in _ACTIVE:
                    continue
            try:
                os.waitpid(pid, os.WNOHANG)
            except OSError:
                pass


def reaper():
    while True:
        time.sleep(2)
        reap()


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
    with _ACTIVE_LOCK:
        p = subprocess.Popen(cmd_argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True)
        _ACTIVE.add(p.pid)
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
    with _ACTIVE_LOCK:
        _ACTIVE.discard(p.pid)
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
        res = kill_others() if req.get("kill_others") else run(req, conn)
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
    _prctl(PR_SET_CHILD_SUBREAPER, 1)        # detached processes stay our descendants (kill_others finds them)
    _prctl(PR_SET_DUMPABLE, 0)               # with CAP_SYS_PTRACE dropped, nothing in the container can ptrace us
    threading.Thread(target=reaper, daemon=True).start()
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
