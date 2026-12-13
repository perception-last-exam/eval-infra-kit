Work in /work. Read /task/bom.json (the superset inventory of objects in scope; not every object listed is measured).

Reconstruct the kitchen scene in Blender 4.5 (+Z up, metres, video frame 0 = Blender frame 1, 16 frames total: 0..15).
Write to /work/output/:
  - scene.blend    (separate mesh per object and declared part; parts parented to their object)
  - manifest.json  (r2s-manifest/1 using the contracted `id` and `class` names from /task/bom.json; real geometry bboxes)
  - camera.json    (OpenCV K and cam_to_world for frames 0..15)

Hollow containers must be modelled with real wall thickness and an open interior.
Countable items (class "fork") use unique ids with `"class": "fork"`.
