#!/bin/bash
# Checks the image's preinstalled packages from inside the agent container (ALIGNMENT.md item 18): every package
# named in requirements/*.in imports at its locked version in both Pythons, torch reaches the trial's GPU, and one
# real geometry operation each runs (a matching package list is not matching behaviour). Writes output/probe.json.
mkdir -p /work/output
cat > /tmp/bl.py <<'BL'
import importlib, importlib.metadata as md, json, re, sys
import bpy, numpy
REQ = "/opt/r2s-pkgs/requirements"
MOD = {"mapbox-earcut": "mapbox_earcut", "pillow": "PIL"}
L = {m.group(1).lower().replace("_", "-"): m.group(2)
     for m in re.finditer(r"^([A-Za-z0-9][\w.-]*)==(\S+)", open(REQ + "/blender-py311.lock").read(), re.M)}
out = {"numpy": numpy.__version__, "python": sys.version.split()[0], "pkgs": {}, "bad": []}
# The package name only: a line may also carry a version range and a comment ("mujoco>=3,<4  # ...").
for n in [re.match(r"[A-Za-z0-9][\w.-]*", l.strip()).group(0) for l in open(REQ + "/blender-py311.in") if l.strip() and not l.startswith("#")]:
    try:
        importlib.import_module(MOD.get(n, n.replace("-", "_")))
        v = md.version(n)
        out["pkgs"][n] = v
        if L.get(n.lower()) != v:
            out["bad"].append(n + " " + v + " installed, " + str(L.get(n.lower())) + " locked")
    except Exception as e:
        out["bad"].append(n + ": " + type(e).__name__ + ": " + str(e)[:150])
try:
    import manifold3d as m
    mesh = (m.Manifold.cube([10, 10, 10], True) - m.Manifold.sphere(6, 32)).to_mesh()
    me = bpy.data.meshes.new("probe")
    me.from_pydata(mesh.vert_properties[:, :3].tolist(), [], mesh.tri_verts.tolist())
    out["bpy_mesh_from_manifold"] = len(me.polygons)
    import cadquery as cq
    out["cadquery_box_volume"] = round(cq.Workplane().box(10, 20, 30).val().Volume(), 6)
except Exception as e:
    out["bad"].append("geometry: " + type(e).__name__ + ": " + str(e)[:150])
json.dump(out, open("/work/output/blender.json", "w"), indent=1)
BL
PYOPENGL_PLATFORM=egl python3 - <<'PY'
import importlib, importlib.metadata as md, json, os, re, subprocess, time
REQ = "/opt/r2s-pkgs/requirements"
MOD = {"opencv-python-headless": "cv2", "pillow": "PIL", "scikit-image": "skimage", "scikit-learn": "sklearn",
       "usd-core": "pxr", "mapbox-earcut": "mapbox_earcut", "pycolmap-cuda12": "pycolmap", "imageio-ffmpeg": "imageio_ffmpeg", "python-fcl": "fcl"}
def names(f):
    # The package name only: a line may also carry a version range and a comment ("mujoco>=3,<4  # ...").
    return [re.match(r"[A-Za-z0-9][\w.-]*", l.strip()).group(0) for l in open(f"{REQ}/{f}") if l.strip() and not l.startswith("#")]
def lock(f):
    return {m.group(1).lower().replace("_", "-"): m.group(2)
            for m in re.finditer(r"^([A-Za-z0-9][\w.-]*)==(\S+)", open(f"{REQ}/{f}").read(), re.M)}
r = {"py312": {}, "bad": [], "geometry": {}}
L = lock("py312.lock")
def threads():
    return int(next(l.split()[1] for l in open("/proc/self/status") if l.startswith("Threads:")))
# Blender first, before this process loads torch, open3d etc.: their thread pools are sized to the machine's cores
# and count against the container's process limit, which the Blender child shares.
r["threads_before_blender"] = threads()
t0 = time.time()
try:
    p = subprocess.run(["blender", "-b", "--factory-startup", "--python-exit-code", "1", "--python", "/tmp/bl.py"],
                       capture_output=True, text=True, timeout=600)
    out = p.stdout + p.stderr
except subprocess.TimeoutExpired as e:
    out = "TIMEOUT after 600 s: " + str((e.stdout or b"")[-300:]) + str((e.stderr or b"")[-300:])
r["blender_seconds"] = round(time.time() - t0, 1)
try:
    r["blender"] = json.load(open("/work/output/blender.json"))
    if r["blender"]["numpy"] != "1.26.4":
        r["bad"].append("blender numpy is " + r["blender"]["numpy"])
    r["bad"] += ["blender " + b for b in r["blender"]["bad"]]
except Exception:
    r["blender"] = {"error": out[-600:]}
    r["bad"].append("blender probe did not run: " + out[-200:])
for n in names("py312.in"):
    try:
        importlib.import_module(MOD.get(n, n.replace("-", "_")))
        v = md.version(n)
        r["py312"][n] = v
        if L.get(n.lower()) != v:
            r["bad"].append(f"py312 {n}: {v} installed, {L.get(n.lower())} locked")
    except Exception as e:
        r["bad"].append(f"py312 {n}: {type(e).__name__}: {e}"[:200])
try:
    import torch
    t0 = time.time()
    a = torch.randn(2048, 2048, device="cuda")
    s = float((a @ a).sum().item())
    r["torch"] = {"version": torch.__version__, "cuda_build": torch.version.cuda, "available": torch.cuda.is_available(),
                  "device": torch.cuda.get_device_name(0), "matmul_finite": s == s, "seconds": round(time.time() - t0, 2)}
except Exception as e:
    r["torch"] = {"error": f"{type(e).__name__}: {e}"[:300]}
    r["bad"].append("torch.cuda: " + r["torch"]["error"])
try:
    # pycolmap: the CUDA build, SIFT and matching on the trial's GPU, and the same package on the CPU
    import tempfile
    import numpy as np
    import pycolmap
    from PIL import Image
    r["pycolmap"] = {"version": pycolmap.__version__, "has_cuda": pycolmap.has_cuda}
    with tempfile.TemporaryDirectory() as d:
        os.mkdir(d + "/im")
        im = np.kron(np.random.default_rng(0).integers(0, 255, (60, 80, 3), np.uint8), np.ones((10, 10, 1), np.uint8))
        for i in range(2):
            Image.fromarray(np.roll(im, 12 * i, 1)).save(f"{d}/im/{i}.png")
        for dev in ("cuda", "cpu"):
            db = f"{d}/{dev}.db"
            pycolmap.extract_features(db, d + "/im", device=getattr(pycolmap.Device, dev))
            pycolmap.match_exhaustive(db, device=getattr(pycolmap.Device, dev))
            with pycolmap.Database.open(db) as q:
                r["pycolmap"][dev + "_matches"] = q.num_inlier_matches()
            if r["pycolmap"][dev + "_matches"] < 500:
                r["bad"].append(f"pycolmap on {dev}: only {r['pycolmap'][dev + '_matches']} matches")
except Exception as e:
    r["bad"].append(f"pycolmap: {type(e).__name__}: {e}"[:300])
def geom(label, fn):
    try:
        r["geometry"][label] = fn()
    except Exception as e:
        r["geometry"][label] = f"ERROR {type(e).__name__}: {e}"[:200]
        r["bad"].append(f"geometry {label}: {r['geometry'][label]}")
def m3d():
    import manifold3d as m
    v = (m.Manifold.cube([10, 10, 10], True) - m.Manifold.sphere(6, 64)).volume()
    assert 0 < v < 1000, v
    return round(v, 3)
def tri():
    import trimesh
    v = trimesh.creation.box(extents=[1, 2, 3]).volume
    assert abs(v - 6) < 1e-9, v
    return v
def cq():
    import cadquery as cq_
    cq_.exporters.export(cq_.Workplane().box(10, 20, 30), "/tmp/box.step")
    v = cq_.importers.importStep("/tmp/box.step").val().Volume()
    assert abs(v - 6000) < 1e-6, v
    return round(v, 6)
def b3d():
    import build123d as b
    v = b.Box(10, 20, 30).volume
    assert abs(v - 6000) < 1e-6, v
    return round(v, 6)
def mgl():
    import moderngl, numpy as np
    ctx = moderngl.create_standalone_context(backend="egl")
    fbo = ctx.simple_framebuffer((64, 64)); fbo.use(); fbo.clear(0.0, 0.0, 0.0, 1.0)
    prog = ctx.program(vertex_shader="#version 330\nin vec2 p; void main() { gl_Position = vec4(p, 0.0, 1.0); }",
                       fragment_shader="#version 330\nout vec4 c; void main() { c = vec4(1.0, 0.0, 0.0, 1.0); }")
    vbo = ctx.buffer(np.array([-1, -1, 1, -1, -1, 1], dtype="f4").tobytes())
    ctx.vertex_array(prog, vbo, "p").render()
    img = np.frombuffer(fbo.read(components=3), dtype=np.uint8).reshape(64, 64, 3)
    red = int((img[:, :, 0] == 255).sum())
    assert 1900 < red < 2200, red                       # the triangle covers half of the 64 x 64 frame
    renderer = ctx.info["GL_RENDERER"]
    # With a GPU the triangle must be drawn on it: a silent fallback to Mesa's CPU renderer also draws it
    # (seen on Docker before the NVIDIA EGL vendor file was added; ALIGNMENT.md item 18).
    if os.environ.get("R2S_GPU", "") != "":
        assert not any(w in renderer.lower() for w in ("llvmpipe", "softpipe", "software")), "CPU renderer: " + renderer
    return {"renderer": renderer, "red_pixels": red}
def o3d():
    import open3d
    v = open3d.geometry.TriangleMesh.create_box(1, 2, 3).get_volume()
    assert abs(v - 6) < 1e-9, v
    return v
for label, fn in (("manifold3d cube minus sphere", m3d), ("trimesh box volume", tri), ("cadquery box to STEP and back", cq),
                  ("build123d box volume", b3d), ("open3d box volume", o3d),
                  ("moderngl triangle drawn headless (EGL)", mgl)):
    geom(label, fn)
r["threads_after_imports"] = threads()
json.dump(r, open("/work/output/probe.json", "w"), indent=1)
open("/work/output/done", "w").write("ok")
PY
