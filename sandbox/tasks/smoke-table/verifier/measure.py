"""Runs inside Blender. Writes the world-space bounding box of every mesh object, in metres."""
import json
import sys

import bpy

out = sys.argv[sys.argv.index("--") + 1]
scale = bpy.context.scene.unit_settings.scale_length or 1.0
dg = bpy.context.evaluated_depsgraph_get()
objects = {}
for ob in bpy.data.objects:
    if ob.type != "MESH":
        continue
    ev = ob.evaluated_get(dg)
    me = ev.to_mesh()
    if len(me.vertices):
        pts = [ev.matrix_world @ v.co for v in me.vertices]
        objects[ob.name] = {"min": [min(p[i] for p in pts) * scale for i in range(3)],
                            "max": [max(p[i] for p in pts) * scale for i in range(3)], "verts": len(pts)}
    ev.to_mesh_clear()
with open(out, "w") as f:
    json.dump({"objects": objects, "unit_scale": scale, "blender": bpy.app.version_string}, f)
