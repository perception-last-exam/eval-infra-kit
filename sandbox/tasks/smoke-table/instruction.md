Work in /work. The task files are in /task (read-only).

Read /task/spec.json and build the scene it describes in Blender 4.5 (run it headless: `blender -b --python your_script.py`).
Units are metres, +Z is up, the floor is z = 0. Use one mesh object per item in the spec, named exactly as in the spec.

Write these four files, then stop:

1. /work/output/scene.blend : the scene.
2. /work/output/manifest.json : {"objects": [{"name": ..., "size_m": [x, y, z], "center_m": [x, y, z]}]}, with the numbers read back from the geometry you built.
3. /work/output/render.png : one 320x240 Cycles render that shows all the objects. Use the GPU if one is available.
4. /work/output/NOTES.md : two lines. Line 1: which render device was used. Line 2: the version of the `trimesh` package, after you install it with `pip install trimesh`.

Do not write outside /work. Internet access is limited to package installs.
