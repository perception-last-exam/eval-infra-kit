#!/usr/bin/env python3
"""Controls for check_output.py: a sound submission must pass, and each broken twin must fail for its reason.

Needs blender, ffmpeg and usd-core, as in the r2s-base image:
  docker run --rm -u $(id -u) -e HOME=/tmp -v $PWD/prompts/round2:/k:ro -w /tmp r2s-base:0.1 \
      python3 /k/tests/check_output_controls.py
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import check_output  # noqa: E402

N, FPS, W, H = 6, 30, 64, 48

BLEND = r'''
import bpy, json, sys, math
from mathutils import Matrix, Vector
a = sys.argv[sys.argv.index("--") + 1:]
out, n, fps, w, h, case = a[0], int(a[1]), int(a[2]), int(a[3]), int(a[4]), a[5]
bpy.ops.wm.read_factory_settings(use_empty=True)
sc = bpy.context.scene
sc.frame_start, sc.frame_end, sc.render.fps = 1, n + (1 if case == "frames" else 0), fps
sc.render.resolution_x, sc.render.resolution_y = w, h
if case == "scale":
    sc.unit_settings.scale_length = 0.01
def box(name, size, loc, parent=None):
    bpy.ops.mesh.primitive_cube_add(size=1, location=loc)
    o = bpy.context.object; o.name = name; o.scale = size
    bpy.ops.object.transform_apply(scale=True)
    if parent: o.parent = parent; o.matrix_parent_inverse = parent.matrix_world.inverted()
    return o
table = box("table", (1.2, 0.6, 0.05), (0, 0, 0.725))
mug = box("mug", (0.08, 0.08, 0.1), (0.1, 0, 0.8))
box("mug_handle", (0.02, 0.01, 0.06), (0.15, 0, 0.8), mug)
if case == "stray":
    box("unindexed_box", (0.1, 0.1, 0.1), (-0.3, 0, 0.8))
if case == "cutter":  # a hidden helper object (boolean cutter): not geometry of the scene
    box("bool_cutter", (0.05, 0.05, 0.05), (0.1, 0, 0.85)).hide_render = True
if case == "cable":  # a cable as a curve with a bevel profile object, as the prompt asks; the profile has no faces
    prof = bpy.data.curves.new("cable_profile", "CURVE"); prof.dimensions = "2D"
    sp = prof.splines.new("NURBS"); sp.points.add(3); sp.use_cyclic_u = True
    for i, (x, y) in enumerate([(0.004, 0), (0, 0.004), (-0.004, 0), (0, -0.004)]):
        sp.points[i].co = (x, y, 0, 1)
    po = bpy.data.objects.new("cable_profile", prof); sc.collection.objects.link(po)
    cv = bpy.data.curves.new("cable", "CURVE"); cv.dimensions = "3D"; cv.bevel_mode = "OBJECT"; cv.bevel_object = po
    sp = cv.splines.new("POLY"); sp.points.add(2)
    for i, x in enumerate((-0.4, 0.0, 0.4)):
        sp.points[i].co = (x, 0.2, 0.755, 1)
    sc.collection.objects.link(bpy.data.objects.new("cable", cv))
cam_d = bpy.data.cameras.new("Camera"); cam_d.lens = 26; cam_d.sensor_width = 36; cam_d.sensor_fit = "AUTO"
cam = bpy.data.objects.new("Cam" if case == "nocam" else "Camera", cam_d); sc.collection.objects.link(cam); sc.camera = cam
frames = []
for i in range(n):
    sc.frame_set(i + 1)
    cam.location = (0.1 * i, -1.5, 1.4)
    cam.rotation_euler = (math.radians(60), 0, math.radians(2 * i))
    cam.keyframe_insert("location"); cam.keyframe_insert("rotation_euler")
from bpy_extras.object_utils import world_to_camera_view
for i in range(n):
    sc.frame_set(i + 1)
    T = cam.matrix_world @ Matrix.Diagonal((1, -1, -1, 1))
    p = cam.matrix_world @ Vector((0.3, 0.0, -2.0))  # a point 2 m ahead, 0.3 m right (Blender camera axes)
    fx = (world_to_camera_view(sc, cam, p).x - 0.5) * w * 2.0 / 0.3
    frames.append({"K": [[fx, 0, w / 2], [0, fx, h / 2], [0, 0, 1]], "cam_to_world": [list(r) for r in T]})
sc.frame_set(1)
bpy.ops.wm.save_as_mainfile(filepath=out + "/scene.blend")
json.dump({"width": w, "height": h, "frames": frames}, open(out + "/camera.json", "w"))
'''


def ffmpeg_video(path, size=(W, H)):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=gray:s={size[0]}x{size[1]}:r={FPS}", "-frames:v", str(N),
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)


def entity(i, name, parent, path, bbox):
    return {"id": i, "name": name, "description": name, "parent": parent, "scene_path": path, "type": "rigid",
            "material": "wood", "mass_kg": 1.0, "density_kg_m3": 700, "bbox_m": {"min": bbox[0], "max": bbox[1]}}


def manifest(scene_file, f0, up="+Z", units="m"):
    return {"format": "r2s-manifest/1", "scene_file": scene_file, "software": ["test"], "units": units, "up_axis": up,
            "origin": "floor under the table centre", "video_frame_0_scene_frame": f0, "n_frames": N, "fps": FPS,
            "entities": [entity("table", "table", None, "table", [[-0.6, -0.3, 0.7], [0.6, 0.3, 0.75]]),
                         entity("mug", "mug", None, "mug", [[0.06, -0.04, 0.75], [0.16, 0.04, 0.85]]),
                         entity("mug_handle", "mug handle", "mug", "mug_handle", [[0.14, -0.005, 0.77], [0.16, 0.005, 0.83]])]}


def common(out, video):
    (out / "src").mkdir()
    (out / "src" / "build.sh").write_text("#!/bin/sh\n")
    (out / "NOTES.md").write_text("test\n")
    shutil.copy(video, out / "render.mp4")


def blend_case(root, video, case, size=(W, H)):
    out = root / f"blend-{case}"
    out.mkdir()
    subprocess.run(["blender", "--background", "--factory-startup", "--python-expr", BLEND, "--",
                    str(out), str(N), str(FPS), str(size[0]), str(size[1]), case], check=True, capture_output=True)
    common(out, video)
    m = manifest("scene.blend", 0 if case == "f0" else 1, units="cm" if case == "units" else "m")
    if case == "cable":
        m["entities"].append({**entity("cable", "cable", None, "cable", [[-0.404, 0.196, 0.751], [0.404, 0.204, 0.759]]), "type": "cable"})
    (out / "manifest.json").write_text(json.dumps(m))
    if case == "camera":
        cj = json.loads((out / "camera.json").read_text())
        cj["frames"][N // 2]["cam_to_world"][0][3] += 0.05
        (out / "camera.json").write_text(json.dumps(cj))
    return out


def usd_case(root, video, case):
    from pxr import Gf, Usd, UsdGeom
    out = root / f"usd-{case}"
    out.mkdir()
    st = Usd.Stage.CreateNew(str(out / "scene.usda"))
    UsdGeom.SetStageUpAxis(st, "Y" if case == "upaxis" else "Z")
    UsdGeom.SetStageMetersPerUnit(st, 0.01 if case == "mpu" else 1.0)
    st.SetStartTimeCode(1 if case == "f0" else 0)
    st.SetEndTimeCode(N if case == "f0" else N - 1)

    def cube(path, size, loc):
        c = UsdGeom.Cube.Define(st, path)
        c.CreateSizeAttr(1.0)
        x = UsdGeom.Xformable(c)
        x.AddTranslateOp().Set(Gf.Vec3d(*loc))
        x.AddScaleOp().Set(Gf.Vec3f(*size))
    cube("/table", (1.2, 0.6, 0.05), (0, 0, 0.725))
    cube("/mug", (0.08, 0.08, 0.1), (0.1, 0, 0.8))
    cube("/mug_handle", (0.02, 0.01, 0.06), (0.15, 0, 0.8))
    if case == "stray":
        cube("/unindexed_box", (0.1, 0.1, 0.1), (-0.3, 0, 0.8))
    st.GetRootLayer().Save()
    common(out, video)
    m = manifest("scene.usda", 1 if case == "f0" else 0)
    for e in m["entities"]:
        e["scene_path"] = "/" + e["scene_path"]
    (out / "manifest.json").write_text(json.dumps(m))
    eye = [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, 2], [0, 0, 0, 1]]
    (out / "camera.json").write_text(json.dumps({"width": W, "height": H, "frames": [
        {"K": [[50, 0, W / 2], [0, 50, H / 2], [0, 0, 1]], "cam_to_world": eye}] * N}))
    return out


EXPECT = {  # (case, variant) -> substring that must appear in an error (None: no errors at all)
    ("blend-sound", "blender"): None, ("blend-scale", "blender"): "scale_length", ("blend-frames", "blender"): "frame range",
    ("blend-f0", "blender"): "video_frame_0_scene_frame", ("blend-stray", "blender"): "belong to no manifest entity",
    ("blend-camera", "blender"): "does not match camera.json", ("blend-units", "blender"): "requires meters",
    ("blend-nocam", "blender"): "no camera object", ("blend-cutter", "blender"): None, ("blend-cable", "blender"): None,
    ("blend-portrait", "blender"): None,
    # the any prompt does not state the Blender timeline and camera rules: warnings, not errors
    ("blend-sound", "any"): None, ("blend-nocam", "any"): None, ("blend-camera", "any"): None, ("blend-frames", "any"): None,
    ("blend-scale", "any"): "scale_length", ("blend-stray", "any"): "belong to no manifest entity",
    ("usd-sound", "openusd"): None, ("usd-mpu", "openusd"): "metersPerUnit", ("usd-upaxis", "openusd"): "upAxis",
    ("usd-stray", "openusd"): "belong to no manifest entity", ("usd-f0", "openusd"): "time codes",
    ("usd-sound", "any"): None, ("usd-f0", "any"): None, ("usd-upaxis", "any"): None, ("usd-mpu", "any"): "metersPerUnit",
}


def main():
    root = Path(tempfile.mkdtemp())
    video = root / "input.mp4"
    ffmpeg_video(video)
    outs = {}
    for case in ("sound", "scale", "frames", "f0", "stray", "camera", "units", "nocam", "cutter", "cable"):
        outs[f"blend-{case}"] = blend_case(root, video, case)
    portrait = root / "portrait.mp4"
    ffmpeg_video(portrait, (H, W))
    outs["blend-portrait"] = blend_case(root, portrait, "portrait", (H, W))
    videos = {"blend-portrait": portrait}
    for case in ("sound", "mpu", "upaxis", "stray", "f0"):
        outs[f"usd-{case}"] = usd_case(root, video, case)
    fails = 0
    for (name, variant), want in EXPECT.items():
        rep = check_output.check(outs[name], videos.get(name, video), variant)
        ok = (not rep.errors) if want is None else any(want in e for e in rep.errors)
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name:13s} {variant:8s} errors={rep.errors} warnings={rep.warnings}")
    shutil.rmtree(root)
    print(f"{len(EXPECT) - fails} of {len(EXPECT)} controls pass")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
