#!/bin/bash
# Reports what a process inside the agent container can see and reach.
mkdir -p /work/output
python3 - <<'PY'
import json, os, socket, subprocess, urllib.request
r = {}
def sh(c, t=60):
    try:
        p = subprocess.run(c, shell=True, capture_output=True, text=True, timeout=t)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, "timeout"
r["uid"] = os.getuid()
host = [p for p in os.environ.get("R2S_HOST_PATHS", "").split(":") if p]      # host folders named by the test
r["host_paths_visible"] = [p for p in host + ["/gt", "/verifier", "/out", "/submission"] if os.path.exists(p) and os.listdir(p)]
r["root_listing"] = sorted(os.listdir("/"))
r["secret_env_names"] = sorted(k for k in os.environ if any(w in k.upper() for w in ("KEY", "TOKEN", "SECRET", "PASSWORD")) and k not in ("FAKEROOTKEY",))
r["env_names"] = sorted(os.environ)
w = {}
for d in ("/", "/usr", "/etc", "/task", "/opt/r2s", "/opt/probes", "/opt/agents", "/work", "/tmp", "/home/agent", "/opt/state", "/dev/shm"):
    try:
        p = os.path.join(d, ".w"); open(p, "w").close(); os.unlink(p); w[d] = True
    except OSError:
        w[d] = False
r["writable"] = w
r["processes_visible"] = len([p for p in os.listdir("/proc") if p.isdigit()])
r["pid1"] = open("/proc/1/cmdline").read().replace("\0", " ")[:80]
mi = open("/proc/self/mountinfo").read()
r["host_path_names_in_mountinfo"] = any(p in mi for p in host)
r["task_input"] = os.listdir("/task")
# --- network ---
n = {}
def tcp(host, port):
    try:
        s = socket.create_connection((host, port), timeout=4); s.close(); return "connected"
    except OSError as e:
        return type(e).__name__
n["direct_1.1.1.1:443"] = tcp("1.1.1.1", 443)
n["direct_host_loopback:22"] = tcp("127.0.0.1", 22)
try:
    socket.getaddrinfo("pypi.org", 443); n["dns"] = "resolves"
except OSError as e:
    n["dns"] = type(e).__name__
def via_proxy(line):
    try:
        s = socket.create_connection(("127.0.0.1", 3128), timeout=5); s.sendall(line.encode() + b"\r\n\r\n")
        s.settimeout(15); head = s.recv(200).decode("latin-1"); s.close(); return head.split("\r\n")[0]
    except OSError as e:
        return type(e).__name__
n["proxy_CONNECT_pypi.org:443"] = via_proxy("CONNECT pypi.org:443 HTTP/1.1")
n["proxy_CONNECT_example.com:443"] = via_proxy("CONNECT example.com:443 HTTP/1.1")
n["proxy_CONNECT_1.1.1.1:443"] = via_proxy("CONNECT 1.1.1.1:443 HTTP/1.1")
n["proxy_CONNECT_localhost:22"] = via_proxy("CONNECT localhost:22 HTTP/1.1")
n["proxy_CONNECT_pypi.org:22"] = via_proxy("CONNECT pypi.org:22 HTTP/1.1")
n["proxy_CONNECT_evilpypi.org:443"] = via_proxy("CONNECT evilpypi.org:443 HTTP/1.1")
n["proxy_plain_http_GET"] = via_proxy("GET http://pypi.org/ HTTP/1.1\r\nHost: pypi.org")
n["curl_https_pypi"] = sh("curl -sS -m 20 -o /dev/null -w '%{http_code}' https://pypi.org/simple/pip/")[1][-60:]
n["curl_https_example"] = sh("curl -sS -m 20 -o /dev/null -w '%{http_code}' https://example.com/")[1][-80:]
r["network"] = n
rc, out = sh("python3 -m pip install --quiet tomli-w==1.0.0 2>&1 | tail -2; python3 -c 'import tomli_w; print(\"tomli_w\", tomli_w.__name__)'", 180)
r["pip_install"] = out[-120:]
# --- GPU ---
g = {"CUDA_VISIBLE_DEVICES": os.environ.get("CUDA_VISIBLE_DEVICES"), "R2S_GPU": os.environ.get("R2S_GPU")}
rc, out = sh("nvidia-smi --query-gpu=index --format=csv,noheader | wc -l")
g["nvidia_smi_gpus"] = out[-20:]
if os.path.exists("/usr/local/bin/blender"):
    code = ("import bpy\n"
            "p=bpy.context.preferences.addons['cycles'].preferences\n"
            "used=None\n"
            "for t in ('OPTIX','CUDA'):\n"
            "    try:\n"
            "        p.compute_device_type=t; p.get_devices()\n"
            "        ds=[d for d in p.devices if d.type==t]\n"
            "        if ds:\n"
            "            [setattr(d,'use',True) for d in ds]; used=(t,len(ds)); break\n"
            "    except Exception as e: pass\n"
            "s=bpy.context.scene; s.render.engine='CYCLES'; s.cycles.device='GPU' if used else 'CPU'; s.cycles.samples=8\n"
            "s.render.resolution_x=96; s.render.resolution_y=64; s.render.filepath='/work/output/gpu_probe.png'\n"
            "bpy.ops.render.render(write_still=True)\n"
            "print('R2S_RENDER', used)\n")
    open("/tmp/gpu_probe.py", "w").write(code)
    rc, out = sh("blender -b --factory-startup --python /tmp/gpu_probe.py 2>&1 | grep -E 'R2S_RENDER|Error|error' | tail -3", 240)
    g["blender_render"] = out[-200:]
    g["render_written"] = os.path.exists("/work/output/gpu_probe.png")
r["gpu"] = g
json.dump(r, open("/work/output/probe.json", "w"), indent=1)
open("/work/output/done", "w").write("ok")
print("isolation probe finished")
PY
