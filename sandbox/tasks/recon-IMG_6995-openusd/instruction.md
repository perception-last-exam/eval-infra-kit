Based on the video `input.mp4` in this folder, recreate the wooden tabletop and everything on it: the black small-parts drawer cabinet with all its drawers and their contents, the bowl on top of it, the breadboard electronics assembly with its black mounting plate and all its wires, the cables and other loose items, and all the surrounding walls and surfaces as a 3D scene in OpenUSD. Model every object individually and place it in exactly the right location.

## Goal

Make the highest-quality, most fine-grained reconstruction you can. Reconstruct every object meticulously, true to its real shape, color, pattern, texture, transparency, reflectivity, size, material, composition, volume, mass, density, temperature, orientation, the opening of hinged parts, the bending of flexible things, and position relative to everything else, including how any of these change during the video. Metric accuracy comes first.

After you finish, hidden questions about this scene will be answered by measuring your reconstruction. They can be about any required object or part within the bound. Anything required but missing from your reconstruction cannot be measured and counts as wrong.

## What to reconstruct

- **Human exclusion.** If any real people or human body parts appear in `input.mp4`, including partial views such as hands, arms, faces or feet, exclude them from the 3D scene, `manifest.json` and every frame of `render.mp4`. This applies even when they are within the reconstruction bound or interact with objects. Reconstruct the objects they hold or move, including those objects' motion, while omitting the people and body parts. Do not preserve their appearance in textures, reflections or composited video.
- **Objects.** Every remaining object within the bound is its own object, never merged with another. Anything that is not bound or fixed to something else is a separate object. Things outside the bound are optional.
- **Parts.** Wherever the video shows them, model an object's parts as separate children of that object: lids, caps, handles, buttons, hooks, plugs, legs, drawers, doors, wheels. Small and thin things count.
- **Geometry.** Real 3D geometry at true scale. Solid things are closed (watertight) meshes. Containers have their real wall thickness and an open interior, so their capacity can be measured. Billboards, image planes, point clouds and Gaussian splats are not accepted as final geometry.
- **Placement.** Objects resting on something touch it, nothing floats or passes through anything else, and real gaps stay open.
- **Flexible things** (cables, cords, cloth, bags, paper). Model the shape they actually have, with their real length and thickness. Keep each cable, cord or strap as a curve along its centerline with a thickness, so its length can be read.
- **Liquids and granular materials** (water, coffee, oil, sand, rice, sugar). Each body is its own closed mesh that fills exactly the space it occupies: a liquid follows its container's inner wall up to its surface level. Small things you can count (drops, beads, pills, screws, grains) are modelled one by one. If a liquid or granular material moves during the video, also export it as particles that follow the material over time (format below).
- **Physical properties.** For every object and part, record its material, density and mass; for anything noticeably hotter or colder than the room, its temperature; for mixtures (drinks, food, alloys, fabric blends), its composition.
- **Joints.** For anything hinged, sliding or articulated, robots included, model the moving parts separately and record each joint: its type, axis, pivot and current value.
- **Camera.** Recover the camera's intrinsics and its pose at every frame of the video.
- **Motion.** If any included object moves or changes shape during the video, animate it so that the scene matches the video at every frame, with real people and human body parts omitted.
- **Appearance.** Match each object's color, pattern, texture, transparency and reflectivity.

## Coordinate system

Choose whatever origin and horizontal orientation you find helpful. One axis must point straight up, against gravity: set the stage's `upAxis` to `Z` or `Y` and make that axis point up. Use meters: `metersPerUnit = 1`. In the manifest, say what you put at the origin.

## Output

Write everything to `output/`:

```
output/
  scene.usda       the reconstruction (.usd, .usdc or .usdz are also fine)
  manifest.json    every object and part, with physical properties
  camera.json      the camera at every video frame
  render.mp4       the scene rendered through that camera
  particles/       only for liquids or granular material that move
  src/             all the code you wrote; src/build.sh rebuilds output/ from scratch
  NOTES.md         what you did, your assumptions, and what you are least sure of
```

Keep intermediate files in `work/`, not in `output/`.

### scene.usda
- **Authoring.** Author with OpenUSD (`pxr`, e.g. from `usd-core`) or any tool that writes USD; record the software in the manifest. Layers, references and textures the stage uses go inside `output/` with relative paths.
- **Prims.** Everything sits under one default prim, `/World`. Each object and part is its own prim with a unique path, and a part is a child prim of its object. Separate objects are never nested in each other, not even a liquid in its bottle; use `relations` in the manifest instead.
- **What counts as geometry.** An entity's geometry is every `UsdGeom` gprim at or under its prim, with transforms and time samples applied. Store final polygons (`subdivisionScheme = "none"`) and no renderer-side displacement.
- **Physics.** Make the stage simulation-ready with UsdPhysics:
  - `RigidBodyAPI` and `CollisionAPI` on movable objects; `CollisionAPI` on fixed ones;
  - `MassAPI` with `physics:mass` and `physics:density`, matching the manifest;
  - UsdPhysics joints (revolute, prismatic) for hinged and articulated objects and robots.
- **Materials.** `UsdPreviewSurface`.
- **Time.** Set `timeCodesPerSecond` to the video's frame rate, `startTimeCode = 0` and `endTimeCode = N − 1`, so time code i is video frame i. Animate with time samples.
- **Camera.** One `UsdGeom.Camera` at `/World/Camera` matching `camera.json` at every time code.
- **Check.** Run `usdchecker` on the stage.

### manifest.json
```json
{
  "format": "r2s-manifest/1",
  "scene_file": "scene.usda",
  "software": ["usd-core 25.11"],
  "units": "m",
  "up_axis": "+Z",
  "origin": "what is at (0, 0, 0), in words",
  "video_frame_0_scene_frame": 0,
  "n_frames": 887,
  "fps": 30,
  "room_temperature_c": 22,
  "entities": [
    {
      "id": "tape_measure",
      "name": "pink tape measure",
      "description": "pink retractable tape measure lying flat at the front left of the desk, hook pointing right",
      "parent": null,
      "scene_path": "/World/tape_measure",
      "type": "rigid",
      "material": "pink ABS plastic case, steel tape and hook",
      "density_kg_m3": 1300,
      "mass_kg": 0.115,
      "bbox_m": {"min": [0.112, -0.083, 0.751], "max": [0.181, -0.020, 0.788]},
      "relations": [{"type": "on", "target": "desk_top"}]
    }
  ]
}
```
The values in the example are illustrative.

Every object and every part gets an entry, and every mesh in the scene belongs to exactly one entity.

Required for every entity:
- `id` (unique; lowercase letters, digits and underscores) and `name`.
- `description`: enough to tell this entity apart from every other one, such as its color, position and distinctive features.
- `parent`: the `id` of the object this is a part of, or `null` for a separate object.
- `scene_path`: the prim path.
- `type`: `rigid`, `articulated`, `deformable`, `cable`, `cloth`, `liquid`, `granular`, `robot`, or your own word.
- `material`.
- `mass_kg`: this entity together with its parts, without whatever it holds. A full bottle is the bottle entity plus the liquid entity.
- `density_kg_m3`: the density of its main material.
- `bbox_m`: the world-axis-aligned box of its geometry at video frame 0, computed from the geometry by code.

Add these when they apply:
- `temperature_c`.
- `composition`: mass fractions, e.g. `{"water": 0.9, "sugar": 0.1}`.
- `relations`: a list of `{type, target}`, where `type` is `on`, `inside`, `attached_to`, `plugged_into`, `touching`, `holding` or your own word.
- `joints`: a list of `{name, type, child, axis, pivot, value, values}`:
  - `type` is `revolute`, `prismatic` or `other`;
  - `child` is the part that moves;
  - `axis` and `pivot` are in world coordinates at frame 0;
  - `value` is in degrees or meters at frame 0;
  - `values` gives one value per video frame; add it if the joint moves.
- `particles`: the path of its particle file.
- `landmarks`: named points on its surface at frame 0, e.g. `{"hook_tip": [x, y, z]}`.
- `notes`.

### camera.json
```json
{
  "width": 1080,
  "height": 1920,
  "frames": [
    {"K": [[fx, 0, cx], [0, fy, cy], [0, 0, 1]],
     "cam_to_world": [[r11, r12, r13, tx], [r21, r22, r23, ty], [r31, r32, r33, tz], [0, 0, 0, 1]]}
  ]
}
```
- **Frames.** One entry per video frame, in order, so entry i is video frame i.
- **Axes.** OpenCV convention: the camera looks along its +z, with +x right and +y down in the image.
- **Pixels.** Pixel (0, 0) is the top-left corner of the image, and the first pixel's center is at (0.5, 0.5).
- **Pose.** `cam_to_world` maps camera coordinates to world coordinates, in meters. USD cameras look along their local −Z with +Y up, so convert.
- **Optional.** `"distortion": {"model": "opencv", "k1": ..., "k2": ..., "p1": ..., "p2": ..., "k3": ...}`.

### render.mp4
- **Source.** An H.264 MP4 rendered from the scene through `camera.json`, with any renderer that reads the USD stage (usdrecord, Blender's USD importer, Omniverse, Isaac Sim, …).
- **Human exclusion.** No real people or human body parts may appear in any rendered frame, even if they appear in the corresponding input frame.
- **Match the input.** Same frame count, frame rate and resolution as `input.mp4`; check both with `ffprobe -count_frames`.
- **Engine.** Any render engine and quality.

### particles/<id>.npz
For each liquid or granular material that moves:
- `pos`: float32 array, shape (N_frames, N_particles, 3), in world meters, NaN where a particle does not exist at that frame. Column j is the same bit of material at every frame.
- `volume_m3`: float32 array, shape (N_particles,), the volume of material each particle stands for.

The material's closed mesh in the scene must still match it at every frame.

## Software

Preinstalled, at versions fixed for this benchmark, in the system Python 3.12 unless marked. Install anything else you need from PyPI, preferably into a virtual environment rather than the system:
- **3D and rendering:** Blender 4.5 (`bpy`, `bmesh`, `mathutils`; headless: `blender --background --python script.py`); OpenUSD (`usd-core`: `pxr.Usd`, `UsdGeom`, `UsdPhysics`, `UsdShade`; `usdcat`, `usdchecker`, `usdrecord`); trimesh, Open3D, PyMeshLab, manifold3d, shapely, meshio, pymeshfix, python-fcl, PyVista, Mitsuba 3, pyrender.
- **CAD:** CadQuery, build123d.
- **Inside Blender's own Python** (for `blender --python` scripts): SciPy, trimesh, manifold3d, shapely, CadQuery, build123d, next to Blender's NumPy.
- **Video and images:** FFmpeg, FFprobe, OpenCV, Pillow, imageio, PyAV.
- **Numerics and simulation:** NumPy, SciPy, PyTorch (CUDA), scikit-image, scikit-learn, kornia, MuJoCo, PyBullet, Blender physics (rigid body, cloth, Mantaflow fluids).
- **Vision:** pycolmap (COLMAP's library: features, matching, camera solving).

## Rules

- **One source of information.** `input.mp4` is your only source of information about this scene. Work inside this folder, and do not read files elsewhere on this machine except installed software and its documentation.
- **Internet.** Use it only to install software and read documentation. Never look up the objects in this scene, their products or their specifications. Do not download pretrained models or model weights.
- **Work alone.** Nobody will answer questions, so make reasonable assumptions, write them in NOTES.md, and keep going until you are done.
- **Before finishing:**
  - compare renders of your scene against video frames from across the whole video, and fix what disagrees, allowing for the deliberate exclusion of real people and human body parts;
  - confirm that no real people or human body parts are included in the scene, manifest or rendered video;
  - reopen the scene file in a fresh process and confirm that every manifest entity resolves to its geometry and that its `bbox_m` matches;
  - confirm that `camera.json` has one entry per video frame;
  - confirm that `render.mp4` matches `input.mp4` in frame count, frame rate and resolution.
