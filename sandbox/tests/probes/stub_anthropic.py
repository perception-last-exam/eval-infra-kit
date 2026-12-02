#!/usr/bin/env python3
"""A fake Anthropic Messages API for plumbing tests. Runs INSIDE the container on 127.0.0.1:<port>.

It lets the real Claude Code binary run a full turn with a dummy key and no model:
  - first request that offers tools  -> one Bash tool call that writes /work/output/done
  - request that carries a tool result -> a closing text message
  - anything else -> a short text message
Every request is logged to /work/stub_requests.jsonl (path, model, stream flag, tool count).
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import os

LOG = os.environ.get("STUB_LOG", "/work/stub_requests.jsonl")   # tests on the host point it elsewhere
COMMAND = os.environ.get("STUB_COMMAND", "mkdir -p /work/output && echo ok > /work/output/done && echo stub-tool-ran")
COMMAND_RESUME = os.environ.get("STUB_COMMAND_RESUME", COMMAND)     # used when the conversation already has assistant turns


def has_tool_result(body):
    for m in reversed(body.get("messages", [])):
        if m.get("role") != "user":
            continue
        c = m.get("content")
        return isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)
    return False


def plan(body):
    tools = [t.get("name") for t in body.get("tools", [])]
    if "Bash" in tools and not has_tool_result(body):
        resumed = any(m.get("role") == "assistant" for m in body.get("messages", []))
        return [{"type": "tool_use", "id": "toolu_stub_%04d" % len(body.get("messages", [])), "name": "Bash",
                 "input": {"command": COMMAND_RESUME if resumed else COMMAND, "description": "Create the marker file"}}], "tool_use"
    text = "Done. The marker file is written." if has_tool_result(body) else "ok"
    return [{"type": "text", "text": text}], "end_turn"


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._json(200, {"data": [], "has_more": False})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        with open(LOG, "a") as f:
            f.write(json.dumps({"t": time.time(), "path": self.path, "model": body.get("model"), "stream": bool(body.get("stream")),
                                "tools": len(body.get("tools", [])), "messages": len(body.get("messages", [])),
                                # which key arrived (a hash, never the key): tests check the meter swapped it in
                                "key_sha": __import__("hashlib").sha256((self.headers.get("x-api-key") or "").encode()).hexdigest()[:16],
                                "authorization": bool(self.headers.get("authorization"))}) + "\n")
        if "count_tokens" in self.path:
            return self._json(200, {"input_tokens": 100})
        if "/v1/messages" not in self.path:
            return self._json(200, {})
        blocks, stop = plan(body)
        usage = {"input_tokens": 120, "output_tokens": 30, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        msg = {"id": "msg_stub_%d" % int(time.time() * 1000), "type": "message", "role": "assistant", "model": body.get("model", "stub"),
               "content": blocks, "stop_reason": stop, "stop_sequence": None, "usage": usage}
        if not body.get("stream"):
            return self._json(200, msg)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()

        def ev(name, data):
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        ev("message_start", {"type": "message_start", "message": {**msg, "content": [], "stop_reason": None,
                                                                    "usage": {**usage, "output_tokens": 1}}})
        for i, b in enumerate(blocks):
            if b["type"] == "text":
                ev("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
                ev("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": b["text"]}})
            else:
                ev("content_block_start", {"type": "content_block_start", "index": i,
                                           "content_block": {"type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}})
                ev("content_block_delta", {"type": "content_block_delta", "index": i,
                                           "delta": {"type": "input_json_delta", "partial_json": json.dumps(b["input"])}})
            ev("content_block_stop", {"type": "content_block_stop", "index": i})
        ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 30}})
        ev("message_stop", {"type": "message_stop"})
        self.close_connection = True


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
