#!/bin/bash
# What the proxy answers for package hosts and for hosts that serve model weights (blocked since 2026-12-12),
# asked from inside the agent container, plus one real HTTPS fetch of each kind.
mkdir -p /work/output
python3 - <<'PY'
import json, socket, subprocess
def via_proxy(host):
    try:
        s = socket.create_connection(("127.0.0.1", 3128), timeout=5); s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
        s.settimeout(15); head = s.recv(200).decode("latin-1"); s.close(); return head.split("\r\n")[0]
    except OSError as e:
        return type(e).__name__
def curl(url):
    p = subprocess.run(["curl", "-sS", "-m", "25", "-o", "/dev/null", "-w", "%{http_code}", url], capture_output=True, text=True)
    return (p.stdout + p.stderr).strip()[-80:]
allowed = ["pypi.org", "files.pythonhosted.org", "github.com", "codeload.github.com", "raw.githubusercontent.com"]
blocked = ["huggingface.co", "cdn-lfs.huggingface.co", "hf.co", "cas-bridge.xethub.hf.co", "objects.githubusercontent.com",
           "release-assets.githubusercontent.com", "media.githubusercontent.com", "download.pytorch.org"]
r = {"allowed": {h: via_proxy(h) for h in allowed}, "blocked": {h: via_proxy(h) for h in blocked},
     "curl_pypi": curl("https://pypi.org/simple/pip/"), "curl_huggingface": curl("https://huggingface.co/api/models?limit=1"),
     "curl_pytorch_weights": curl("https://download.pytorch.org/models/resnet18-f37072fd.pth")}
json.dump(r, open("/work/output/probe.json", "w"), indent=1)
open("/work/output/done", "w").write("ok")
PY
