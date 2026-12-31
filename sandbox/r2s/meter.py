"""Host-side model meter: the agent's only route to its model API on API-key runs.

The agent container holds no API key. Its CLI points at a plain-HTTP base URL inside the container
(127.0.0.1:3129); incontainer/relay.py pipes that port to this meter over a unix socket. The meter:

  - forwards only the provider's generation, token-count and model-list paths (anything else: 403);
  - drops the client's auth headers and adds the real key, which lives only in this process's environment;
  - enforces one output-token budget for the whole trial, subagents and side calls included. A request is
    admitted only while (tokens spent + output caps reserved by requests in flight) is under the budget, so
    parallel calls can overshoot by at most the last admitted reply. A refused request gets a 400 in the
    provider's own error format, and the state is marked exhausted;
  - reads every reply to the end, even if the agent stops reading, so abandoned replies still count;
  - never guesses: a successful generation whose usage it cannot read is counted as `unread`, and the
    runner records the trial as pending;
  - refuses WebSocket upgrades and chunked request bodies (it must see whole requests);
  - writes its counters to a state file after every request and reloads them on start, so a resumed
    trial keeps its budget.

Run: python -m r2s.meter --sock PATH --state PATH --log PATH --provider anthropic|openai [--budget N]
     [--upstream http://127.0.0.1:PORT]   (tests: plain-HTTP stub instead of the provider)
The key is read from the environment variable R2S_METER_KEY; extra upstream headers from
R2S_METER_HEADERS (JSON object). Neither is ever logged.
"""
import argparse
import asyncio
import ctypes
import json
import os
import signal
import ssl
import time
from urllib.parse import urlsplit

HEAD_LIMIT = 65536
BODY_LIMIT = 64 << 20
KEEP_LIMIT = 64 << 20            # bytes of a reply kept for usage parsing
DEFAULT_RESERVE = 64000          # output tokens reserved for a request that names no cap

PROVIDERS = {
    "anthropic": {
        "host": "api.anthropic.com",
        "generate": {"/v1/messages"},
        "free": {"/v1/messages/count_tokens"},
        "get_prefix": "/v1/models",
        "cap_field": "max_tokens",
    },
    "openai": {
        "host": "api.openai.com",
        "generate": {"/v1/responses", "/v1/chat/completions"},
        "free": set(),
        "get_prefix": "/v1/models",
        "cap_field": "max_output_tokens",
    },
}
DROP_HEADERS = {"host", "authorization", "x-api-key", "connection", "keep-alive", "proxy-authorization",
                "proxy-connection", "accept-encoding", "transfer-encoding", "content-length", "upgrade", "te",
                "anthropic-workspace-id"}


def budget_error(provider, msg):
    if provider == "anthropic":
        return {"type": "error", "error": {"type": "invalid_request_error", "message": msg}}
    return {"error": {"message": msg, "type": "invalid_request_error", "code": "r2s_budget_exhausted", "param": None}}


def dechunk(data):
    out, i = bytearray(), 0
    while True:
        j = data.find(b"\r\n", i)
        if j < 0:
            break
        try:
            size = int(data[i:j].split(b";")[0], 16)
        except ValueError:
            break
        if size == 0:
            break
        out += data[j + 2:j + 2 + size]
        i = j + 2 + size + 2
    return bytes(out)


def parse_usage(provider, body, content_type):
    """Returns (output_tokens, input_tokens) or None when no usage can be read."""
    def from_obj(u):
        if not isinstance(u, dict):
            return None
        if provider == "anthropic":
            if "output_tokens" not in u:
                return None
            inp = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            return int(u["output_tokens"]), inp
        if "output_tokens" in u:
            return int(u["output_tokens"]), int(u.get("input_tokens") or 0)
        if "completion_tokens" in u:
            return int(u["completion_tokens"]), int(u.get("prompt_tokens") or 0)
        return None

    text = body.decode("utf-8", "replace")
    if "event-stream" in content_type or text.lstrip().startswith(("event:", "data:")):
        out, inp, seen = None, 0, False
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except ValueError:
                continue
            t = ev.get("type", "")
            if provider == "anthropic":
                if t == "message_start":
                    u = from_obj(ev.get("message", {}).get("usage"))
                    if u:
                        inp = u[1]        # the output count comes with message_delta; a stream cut off before it stays unread
                elif t == "message_delta" and isinstance(ev.get("usage"), dict) and "output_tokens" in ev["usage"]:
                    out, seen = int(ev["usage"]["output_tokens"]), True     # cumulative
            else:
                if t in ("response.completed", "response.incomplete", "response.failed"):
                    u = from_obj(ev.get("response", {}).get("usage"))
                    if u:
                        out, inp, seen = u[0], u[1], True
                elif isinstance(ev.get("usage"), dict):                     # chat completions with include_usage
                    u = from_obj(ev["usage"])
                    if u:
                        out, inp, seen = u[0], u[1], True
        return (out, inp) if seen and out is not None else None
    try:
        return from_obj(json.loads(text).get("usage"))
    except (ValueError, AttributeError):
        return None


class Meter:
    def __init__(self, provider, budget, state_path, log_path, upstream, key, extra_headers):
        self.p, self.provider, self.budget = PROVIDERS[provider], provider, budget
        self.state_path, self.key, self.extra = state_path, key, extra_headers
        u = urlsplit(upstream or f"https://{self.p['host']}")
        self.up_tls, self.up_host = u.scheme == "https", u.hostname
        self.up_port = u.port or (443 if self.up_tls else 80)
        self.host_header = self.p["host"] if upstream is None else u.netloc
        self.log = open(log_path, "a", buffering=1)
        self.reserved = 0
        self.n = 0
        self.s = {"provider": provider, "budget": budget, "output_tokens": 0, "input_tokens": 0, "requests": 0,
                  "refused_budget": 0, "refused_other": 0, "unread": 0, "upstream_errors": 0, "exhausted": False}
        try:
            old = json.loads(open(state_path).read())
            for k in self.s:
                if k in old and k not in ("provider", "budget"):
                    self.s[k] = old[k]
            self.s["restarts"] = old.get("restarts", 0) + 1
        except (OSError, ValueError):
            pass
        self.save()

    def save(self):
        self.s["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=1)
        os.replace(tmp, self.state_path)

    def record(self, **kw):
        kw["t"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.log.write(json.dumps(kw) + "\n")

    async def reply(self, writer, code, obj):
        body = json.dumps(obj).encode()
        writer.write(f"HTTP/1.1 {code} r2s\r\ncontent-type: application/json\r\ncontent-length: {len(body)}\r\n"
                     "connection: close\r\n\r\n".encode() + body)
        try:
            await writer.drain()
        except OSError:
            pass
        writer.close()

    async def refuse(self, writer, code, msg, rid, kind="refused_other", **kw):
        self.s[kind] += 1
        self.save()
        self.record(id=rid, verdict="deny", reason=msg, **kw)
        await self.reply(writer, code, budget_error(self.provider, f"r2s meter: {msg}"))

    async def handle(self, reader, writer):
        self.n += 1
        rid = self.n
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=60)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, OSError):
            writer.close()
            return
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, _ = lines[0].split(" ", 2)
        except ValueError:
            return await self.refuse(writer, 400, "bad request line", rid)
        headers = []
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers.append((k.strip(), v.strip()))
        hmap = {k.lower(): v for k, v in headers}
        path = target.split("?", 1)[0]
        if hmap.get("upgrade") or "upgrade" in hmap.get("connection", "").lower():
            return await self.refuse(writer, 400, "WebSocket and other upgrades are not allowed", rid, path=path)
        if "chunked" in hmap.get("transfer-encoding", "").lower():
            return await self.refuse(writer, 411, "chunked request bodies are not allowed", rid, path=path)
        generate = method == "POST" and path in self.p["generate"]
        free = (method == "POST" and path in self.p["free"]) or (method == "GET" and path.startswith(self.p["get_prefix"]))
        if not (generate or free):
            return await self.refuse(writer, 403, f"{method} {path} is not an allowed model API call", rid, path=path)
        n = int(hmap.get("content-length") or 0)
        if n > BODY_LIMIT:
            return await self.refuse(writer, 413, "request body too large", rid, path=path)
        try:
            body = await asyncio.wait_for(reader.readexactly(n), timeout=120) if n else b""
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
            writer.close()
            return
        reserve = 0
        if generate:
            try:
                cap = json.loads(body or b"{}").get(self.p["cap_field"])
            except (ValueError, AttributeError):
                cap = None
            reserve = int(cap) if isinstance(cap, int) and cap > 0 else DEFAULT_RESERVE
            if self.budget is not None and self.s["output_tokens"] + self.reserved >= self.budget:
                self.s["exhausted"] = True
                return await self.refuse(writer, 400, f"output-token budget of {self.budget} is used up", rid,
                                         kind="refused_budget", path=path, spent=self.s["output_tokens"])
            self.reserved += reserve
        t0 = time.time()
        try:
            await self.forward(method, target, path, headers, body, writer, generate, rid, t0, reserve)
        finally:
            self.reserved -= reserve

    async def forward(self, method, target, path, headers, body, writer, generate, rid, t0, reserve):
        out = [f"{method} {target} HTTP/1.1", f"Host: {self.host_header}"]
        out += [f"{k}: {v}" for k, v in headers if k.lower() not in DROP_HEADERS]
        if self.provider == "anthropic":
            out.append(f"x-api-key: {self.key}")
        else:
            out.append(f"Authorization: Bearer {self.key}")
        out += [f"{k}: {v}" for k, v in self.extra.items()]
        out += ["Accept-Encoding: identity", "Connection: close", f"Content-Length: {len(body)}", "", ""]
        try:
            ctx = ssl.create_default_context() if self.up_tls else None
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(
                self.up_host, self.up_port, ssl=ctx, server_hostname=self.up_host if ctx else None), timeout=30)
            up_w.write("\r\n".join(out).encode("latin-1") + body)
            await up_w.drain()
        except (OSError, asyncio.TimeoutError, ssl.SSLError) as e:
            self.s["upstream_errors"] += 1
            self.save()
            self.record(id=rid, verdict="error", path=path, reason=f"upstream: {type(e).__name__}")
            return await self.reply(writer, 502, budget_error(self.provider, "r2s meter: cannot reach the model API"))
        kept, client_ok = bytearray(), True
        try:
            while True:
                chunk = await up_r.read(65536)
                if not chunk:
                    break
                if len(kept) < KEEP_LIMIT:
                    kept += chunk
                if client_ok:                       # keep reading upstream even if the agent went away
                    try:
                        writer.write(chunk)
                        await writer.drain()
                    except (OSError, ConnectionError):
                        client_ok = False
        except (OSError, ssl.SSLError):
            pass
        finally:
            up_w.close()
            try:
                writer.close()
            except OSError:
                pass
        raw = bytes(kept)
        hend = raw.find(b"\r\n\r\n")
        rhead = raw[:hend].decode("latin-1", "replace") if hend >= 0 else ""
        rbody = raw[hend + 4:] if hend >= 0 else b""
        try:
            status = int(rhead.split(" ", 2)[1])
        except (IndexError, ValueError):
            status = 0
        rh = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in rhead.split("\r\n")[1:] if ":" in ln)}
        if "chunked" in rh.get("transfer-encoding", "").lower():
            rbody = dechunk(rbody)
        rec = {"id": rid, "verdict": "allow", "path": path, "status": status, "ms": int((time.time() - t0) * 1000),
               "reserve": reserve, "client_left": not client_ok}
        if generate:
            self.s["requests"] += 1
            usage = parse_usage(self.provider, rbody, rh.get("content-type", ""))
            if usage:
                self.s["output_tokens"] += usage[0]
                self.s["input_tokens"] += usage[1]
                rec.update(output=usage[0], input=usage[1])
            elif 200 <= status < 300:
                self.s["unread"] += 1                     # never guessed; the runner makes the trial pending
                rec["usage"] = "unread"
            if self.budget is not None and self.s["output_tokens"] >= self.budget:
                self.s["exhausted"] = True
            self.save()
        self.record(**rec)


async def serve(sock_path, meter):
    sock_path = os.path.abspath(sock_path)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    os.chdir(os.path.dirname(sock_path))            # unix socket paths are limited to 108 bytes
    server = await asyncio.start_unix_server(meter.handle, path=os.path.basename(sock_path), limit=HEAD_LIMIT)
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
    ap.add_argument("--state", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--provider", required=True, choices=sorted(PROVIDERS))
    ap.add_argument("--budget", type=int, default=None, help="output tokens for the whole trial; omit to count only")
    ap.add_argument("--upstream", default=None, help="tests only: a plain-HTTP stub to forward to")
    a = ap.parse_args()
    try:  # die with the runner
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
    except OSError:
        pass
    key = os.environ.pop("R2S_METER_KEY", "")
    if not key:
        raise SystemExit("R2S_METER_KEY is not set")
    extra = json.loads(os.environ.pop("R2S_METER_HEADERS", "") or "{}")
    meter = Meter(a.provider, a.budget, os.path.abspath(a.state), os.path.abspath(a.log), a.upstream, key, extra)
    asyncio.run(serve(a.sock, meter))


if __name__ == "__main__":
    main()
