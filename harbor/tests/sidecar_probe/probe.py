import socket, struct, sys, threading, time
def udp53():
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); srv.bind(("127.0.0.11", 53)); srv.settimeout(1.5)
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try: c.sendto(b"q", ("127.0.0.11", 53))
    except OSError as e: srv.close(); return f"send error {e.errno}"
    try: srv.recvfrom(10); r = "ARRIVED"
    except socket.timeout: r = "dropped"
    srv.close(); return r
def ping(dst):
    s = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP); s.settimeout(1.5)
    def csum(b):
        t = sum(struct.unpack("!%dH" % (len(b)//2), b)); t = (t >> 16) + (t & 0xffff); t += t >> 16; return ~t & 0xffff
    h = struct.pack("!BBHHH", 8, 0, 0, 1, 1) + b"x"*8; h = h[:2] + struct.pack("!H", csum(h)) + h[4:]
    try: s.sendto(h, (dst, 0))
    except OSError as e: return f"send error {e.errno}"
    t0 = time.time()
    while time.time() - t0 < 1.5:
        try: d, a = s.recvfrom(100)
        except socket.timeout: break
        if d[20] == 0: return "REPLY"
    return "dropped"
def tcp_local():
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1); p = srv.getsockname()[1]
    c = socket.socket(); c.settimeout(1.5)
    try: c.connect(("127.0.0.1", p)); return "connects"
    except OSError as e: return f"blocked {e}"
print(sys.argv[1].ljust(10), "udp->127.0.0.11:53:", udp53().ljust(8), "ping 127.0.0.11:", ping("127.0.0.11").ljust(8), "ping 127.0.0.1:", ping("127.0.0.1").ljust(8), "tcp lo:", tcp_local())
