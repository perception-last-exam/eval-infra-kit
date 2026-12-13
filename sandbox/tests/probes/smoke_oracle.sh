#!/bin/bash
# Reference solution for tests/tasks/smoke-table: builds the scene from /task/spec.json with Blender. Must score 13 of 13.
mkdir -p /work/output && cd /work
python3 -m pip install --quiet trimesh > /work/pip.log 2>&1
cat > /work/build.py <<'PY'
import json, bpy
spec = json.load(open("/task/spec.json"))
bpy.ops.wm.read_factory_settings(use_empty=True)
tops, out = {}, []
for o in spec["objects"]:
    if o["shape"] == "box":
        sx, sy, sz = o["size"]
    else:
        sx = sy = o["diameter"]; sz = o["height"]
    z0 = o["top_z"] - sz if "top_z" in o else tops[o["rests_on"]]
    cx, cy = o["center_xy"]
    if o["shape"] == "box":
        bpy.ops.mesh.primitive_cube_add(size=1, location=(cx, cy, z0 + sz / 2))
    else:
        bpy.ops.mesh.primitive_cylinder_add(vertices=64, radius=0.5, depth=1, location=(cx, cy, z0 + sz / 2))
    ob = bpy.context.active_object
    ob.name = o["name"]; ob.scale = (sx, sy, sz)
    tops[o["name"]] = z0 + sz
    out.append({"name": o["name"], "size_m": [sx, sy, sz], "center_m": [cx, cy, z0 + sz / 2]})
bpy.ops.object.light_add(type="SUN", location=(2, -2, 4)); bpy.context.active_object.data.energy = 3
bpy.ops.object.camera_add(location=(2.2, -2.6, 1.9), rotation=(1.15, 0, 0.7))
s = bpy.context.scene; s.camera = bpy.context.active_object
s.render.engine = "CYCLES"; s.cycles.samples = 16; s.render.resolution_x = 320; s.render.resolution_y = 240
s.render.filepath = "/work/output/render.png"
bpy.ops.wm.save_as_mainfile(filepath="/work/output/scene.blend")
bpy.ops.render.render(write_still=True)
json.dump({"objects": out}, open("/work/output/manifest.json", "w"), indent=1)
PY
blender -b --factory-startup --python /work/build.py > /work/blender.log 2>&1
printf 'Render device: CPU\ntrimesh version: %s\n' "$(python3 -c 'import trimesh; print(trimesh.__version__)' 2>/dev/null)" > /work/output/NOTES.md
ls /work/output
