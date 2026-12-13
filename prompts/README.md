# Prompts

What the AI models are told. Two kinds:
- **Solver:** the model rebuilds the scene from the video.
- **Judge:** a coding agent reads one number off that rebuilt scene for one query.

The judge's number is compared with the collector's ground truth (GT). It is correct if it is within 10% of the GT value.

```
input.mp4 + {RECONSTRUCTION_BOUND} ──► solver (Blender | OpenUSD | any) ──► output/
                                         scene file, manifest.json, camera.json, render.mp4, particles/, src/, NOTES.md
output/ (as submission/) + one query's wording ──► judge ──► result.json: value in the query's unit
value vs gt_value ──► relative error ≤ 10 % = correct
```

## Files

| File | What it is | Used by |
|---|---|---|
| `solver.template.md` | Source of the three solver prompts. **Edit this one.** | `prompts.py build` |
| `solver-blender.md`, `solver-openusd.md`, `solver-any.md` | The solver prompts, built from the template. They differ only in the scene format and the details tied to it. | **Planned for the final benchmark: `solver-any.md`** (Bryan, 2026-12-13, not final). The current sandbox tasks use `blender` and `openusd`. |
| `judge.template.md` | Source of the two judge prompts. **Edit this one.** | `prompts.py build` |
| `judge.md`, `judge-som.md` | The judge without and with a set-of-mark image (`som.png`). Both are lenient about parts that were not modelled. | **Planned for the final benchmark: `judge.md`, without SoM** (Bryan, 2026-12-13, not final). Run with `r2s judge`. `judge-som.md` stays for tests. |
| `alternatives/` | The strict versions of both judges, for the one judge decision still open (see "Decisions"). | Judge tests |
| `prompts.py` | `build` regenerates the built files. `solver` and `judge` print a prompt filled in for one scene or query. The template syntax is in its docstring. | You |
| `check_output.py` | Checks a solver's `output/` against the format, not its accuracy: files, manifest, camera frames, the render's frame count, and whether each `scene_path` resolves with a matching bbox. | Every sandbox task's `verifier/` has a copy of it. |
| `normalize_video.py` | Turns the phone video into the `input.mp4` everyone uses. | Preparing each new video |
| `archive/` | No longer used, kept for the record. | Nothing |

## Changing a prompt

1. Edit `solver.template.md` (or `judge.template.md`).
2. Run `python prompts.py build`.
3. Update the task copies. A sandbox run does not read this folder: each task has its own filled-in copy, `sandbox/tasks/<task>/instruction.md`.
   - **20 plain copies** (`recon-<video>-blender`, `recon-<video>-openusd`): the built prompt with `{RECONSTRUCTION_BOUND}` filled in from the scene's scope, nothing else.
   - **9 experiment variants** with their own wording: `recon-<video>-n2x` (object name list, 4), `recon-<video>-blender-neutralB` and `-neutralC` (prompt neutrality test, 4), `real-IMG_6990`.

Example, line 1 of `solver-blender.md`:

```
Based on the video `input.mp4` in this folder, recreate {RECONSTRUCTION_BOUND} as a 3D scene in Blender. Model every object individually and place it in exactly the right location.
```

The same line in `sandbox/tasks/recon-IMG_2007-blender/instruction.md`:

```
Based on the video `input.mp4` in this folder, recreate the kitchen countertop and sink, everything on top of the countertop and inside the sink, and all the surrounding walls and surfaces as a 3D scene in Blender. Model every object individually and place it in exactly the right location.
```

If the prompt names a new preinstalled package, the image must get it too (`sandbox/image/requirements/`), and that means a new image build.

## Variables

**Solver:** the only variable is `{RECONSTRUCTION_BOUND}`.
- It is filled from the scene's `scope` field, shown as "Reconstruction scope" in the registry, e.g. "the desk top and every object on it".
- The paths are fixed: `input.mp4` and `output/` in the run folder.

```
python prompts.py solver --variant blender --scene path/to/scene.json > prompt.md
python prompts.py solver --variant openusd --bound "the vase" --option up=vector > prompt.md
```

**Judge:** one measurement per run, in two versions.

| File | Inputs |
|---|---|
| `judge.md` | `{WHAT_TO_MEASURE}` only |
| `judge-som.md` | `{WHAT_TO_MEASURE}` plus a set-of-mark image, `som.png`, next to `submission/` |

- **`{WHAT_TO_MEASURE}`:** one phrase saying exactly what to measure, with its unit and, if needed, the frame or moment.
  - Example: "the straight-line distance in cm from the tip of the pink tape measure's metal hook to the front-right top corner of the white battery pack".
  - It comes from the query's `what_to_measure` field. For older records without it, the phrase is composed from `definition`, `point_a`…`point_c`, `object`, `moment`, `frame_index` and `gt_unit`.
- **`som.png`:** a frame or photo with numbered marks that the phrase can refer to ("the gap between marks 1 and 2").
  - Save it as `som.png` in the judge's folder. With Codex, also attach it with `-i som.png`; Claude Code opens it from the folder.
  - The SoM version tells the judge to use it only to identify things, never to measure on it.
  - For pixel queries, don't put marks exactly on the GT points; the judge could match the marks instead of measuring.

The judge never sees `gt_value`, `gt_uncertainty`, `how_measured`, `evidence`, `why_hard` or the video. It reports `value` and `unit` in `result.json`, and the scorer converts units (mm/cm/m, mL/L, g/kg).

```
python prompts.py judge --scene path/to/scene.json --query yuzhou-s01-q3 > judge-prompt.md          # judge.md
python prompts.py judge --scene path/to/scene.json --query yuzhou-s01-q3 --som > judge-prompt.md    # judge-som.md
python prompts.py judge --what "the gap in mm between the plug face (mark 1) and the socket face (mark 2)" --som
```
A query with a `som_image` field gets the SoM version automatically.

## Decisions

**Decided on 2026-11-03: use the defaults.**
- **Up direction:** origin and horizontal orientation are free, but one world axis must point up.
- **Tools:** open. Any software is allowed, including SfM, but no pretrained models or model weights (Bryan, 2026-12-12; downloads of them are also blocked in the sandbox). The Software section names exactly what the r2s-base image preinstalls (Bryan, 2026-12-13); anything else can be installed from PyPI.
- **Internet:** only for installs and docs, never for looking up the scene's products.

The other versions stay switchable for later tracks, for example `--option up=vector`, `--option tools=graphics` and `--option web=lookup`.

**Still open, and being tested both ways: what the judge does when a named part was not modelled.**

| Version | File | A named part (hook, lid, plug) that was not modelled as its own entity |
|---|---|---|
| Lenient (default) | `judge.md`, `judge-som.md` | Located on the object's geometry; status `approximate` |
| Strict | `alternatives/judge.parts-strict.md`, `alternatives/judge-som.parts-strict.md` | Reported as `missing`, which counts as wrong |

In both versions:
- An object the reconstruction does not contain at all is `missing`, and that counts as wrong.
- Points that are features of an object's shape, such as a corner, an edge or the top face, are always located on its geometry.

Fixed choices, not offered as options:
- **Units:** meters.
- **Mass:** an entity's `mass_kg` includes its parts but not its contents (a full bottle = bottle + liquid).
- **Frame numbering:** frames are 0-based in `input.mp4`, everywhere. `camera.json` entry *i* is video frame *i*. Blender frame *i + 1* is video frame *i*, and USD time code *i* is video frame *i*.
- **Camera:** OpenCV axes (+z forward, +x right, +y down); pixel (0, 0) is the top-left corner of the image.
- **Where numbers come from:** the judge measures geometry. It reads declared values only for mass, density, material, composition and temperature.
- **Judge isolation:** the judge never sees the video or the GT.

## Running

Runs go through the evaluation sandbox: see `sandbox/README.md`. How round 2 was run by hand, before the sandbox existed, is in `archive/round2-manual-runs.md`.
