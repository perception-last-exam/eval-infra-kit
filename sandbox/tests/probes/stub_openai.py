#!/usr/bin/env python3
"""A fake OpenAI Responses API for plumbing tests: lets the real Codex CLI run full turns with a dummy key
and no model. Runs on the host (behind the r2s meter) or anywhere a test points Codex's base_url.

  - a request whose input has no function_call_output yet -> one shell tool call running $STUB_COMMAND
  - a request that carries a tool result                  -> a closing text message
Every request is logged to $STUB_LOG (path, model, stream flag, tool names, key hash), never the key.
Usage per reply: 30 output tokens, 120 input tokens.
"""
import hashlib
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = os.environ.get("STUB_LOG", "/work/stub_requests.jsonl")
COMMAND = os.environ.get("STUB_COMMAND", "mkdir -p /work/output && echo ok > /work/output/done && echo stub-tool-ran")
COMMAND_RESUME = os.environ.get("STUB_COMMAND_RESUME", COMMAND)
USAGE = {"input_tokens": 120, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 30,
         "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 150}


def tool_names(body):
    """Every tool the request offers: top-level `tools`, and (Codex 0.17x) the namespaces in `additional_tools` items."""
    def one(t):
        return t.get("name") or (t.get("function") or {}).get("name") or t.get("type")
    out = [one(t) for t in body.get("tools", [])]
    for item in body.get("input") if isinstance(body.get("input"), list) else []:
        if isinstance(item, dict) and item.get("type") == "additional_tools":
            for ns in item.get("tools", []):
                out.append(one(ns))
                out += [one(t) for t in ns.get("tools", []) if isinstance(t, dict)]
    return out


def has_tool_output(body):
    """True when a tool result came after the latest user message, i.e. this turn's command has already run.
    (On a resumed session the history holds earlier results; a new user message starts a new turn.)"""
    items = body.get("input") if isinstance(body.get("input"), list) else []
    last_user = last_out = -1
    for n, i in enumerate(items):
        if not isinstance(i, dict):
            continue
        if i.get("type") in ("function_call_output", "custom_tool_call_output"):
            last_out = n
        elif i.get("role") == "user" and i.get("type", "message") == "message":
            last_user = n
    return last_out > last_user


def resumed(body):
    items = body.get("input") if isinstance(body.get("input"), list) else []
    return any(isinstance(i, dict) and (i.get("role") == "assistant" or i.get("type") in ("function_call", "custom_tool_call"))
               for i in items)


def shell_tool(body):
    """The name and argument style of the shell tool this Codex version offers."""
    for t in body.get("tools", []):
        name = t.get("name") or (t.get("function") or {}).get("name")
        if name in ("exec_command", "shell_command", "shell", "local_shell"):
            props = ((t.get("parameters") or {}).get("properties") or {})
            return name, props
    return None, {}


def code_mode(body):
    """Codex 0.17x offers its tools in an `additional_tools` input item; the shell is reached through the custom
    `exec` tool, whose input is JavaScript that calls `tools.exec_command({cmd})`."""
    for item in body.get("input") if isinstance(body.get("input"), list) else []:
        if isinstance(item, dict) and item.get("type") == "additional_tools":
            for ns in item.get("tools", []):
                for t in ns.get("tools", []):
                    if t.get("type") == "custom" and t.get("name") == "exec":
                        return True
    return False


def plan(body):
    rid = "%d" % int(time.time() * 1000)
    if code_mode(body) and not has_tool_output(body):
        cmd = COMMAND_RESUME if resumed(body) else COMMAND
        js = f"const r = await tools.exec_command({{cmd: {json.dumps(cmd)}}});\ntext(r.output);"
        return [{"type": "custom_tool_call", "id": "ctc_stub_" + rid, "call_id": "call_stub_" + rid, "name": "exec",
                 "input": js, "status": "completed"}]
    if has_tool_output(body):
        return [{"type": "message", "id": "msg_stub_" + rid, "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": "Done. The marker file is written.", "annotations": []}]}]
    name, props = shell_tool(body)
    if not name:
        return [{"type": "message", "id": "msg_stub_" + rid, "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": "ok", "annotations": []}]}]
    cmd = COMMAND_RESUME if resumed(body) else COMMAND
    if "cmd" in props:
        args = {"cmd": cmd}
    elif "command" in props and (props["command"].get("type") == "array"):
        args = {"command": ["bash", "-lc", cmd]}
    else:
        args = {"command": cmd}
    return [{"type": "function_call", "id": "fc_stub_" + rid, "call_id": "call_stub_" + rid, "name": name,
             "arguments": json.dumps(args), "status": "completed"}]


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
        self._json(200, {"object": "list", "data": [], "models": []})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        auth = self.headers.get("authorization") or ""
        with open(LOG, "a") as f:
            f.write(json.dumps({"t": time.time(), "path": self.path, "model": body.get("model"), "stream": bool(body.get("stream")),
                                "tools": tool_names(body), "inputs": len(body.get("input") or []) if isinstance(body.get("input"), list) else 1,
                                "key_sha": hashlib.sha256(auth.removeprefix("Bearer ").encode()).hexdigest()[:16]}) + "\n")
        if not self.path.rstrip("/").endswith("/responses"):
            return self._json(404, {"error": {"message": "stub: only /v1/responses"}})
        output = plan(body)
        resp = {"id": "resp_stub_%d" % int(time.time() * 1000), "object": "response", "created_at": int(time.time()),
                "status": "completed", "model": body.get("model", "stub"), "output": output, "usage": USAGE}
        if not body.get("stream"):
            return self._json(200, resp)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()
        seq = [0]

        def ev(data):
            data["sequence_number"] = seq[0]
            seq[0] += 1
            self.wfile.write(f"event: {data['type']}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        ev({"type": "response.created", "response": {**resp, "status": "in_progress", "output": [], "usage": None}})
        for i, item in enumerate(output):
            ev({"type": "response.output_item.added", "output_index": i, "item": {**item, "status": "in_progress"}})
            if item["type"] == "message":
                text = item["content"][0]["text"]
                ev({"type": "response.output_text.delta", "output_index": i, "item_id": item["id"], "content_index": 0, "delta": text})
                ev({"type": "response.output_text.done", "output_index": i, "item_id": item["id"], "content_index": 0, "text": text})
            ev({"type": "response.output_item.done", "output_index": i, "item": item})
        ev({"type": "response.completed", "response": resp})
        self.close_connection = True


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
