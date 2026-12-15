# Prompts

What the AI models are told. Two prompts:

- **Inference prompt:** given to the model being tested. It watches the video and rebuilds the scene in 3D.
  (The code calls this model the "solver".)
- **Judge prompt:** given to a judge agent. It reads one number off that rebuilt scene for one measurement.

The judge's number is compared with the collector's ground truth. It is correct if it is within 10% of it.

```
input.mp4 + the scene's scope ──► model + inference prompt ──► output/
                                  scene file, manifest.json, camera.json, render.mp4, particles/, src/, NOTES.md
output/ + one measurement phrase ──► judge + judge prompt ──► result.json: a value in the asked unit
value vs ground truth ──► relative error ≤ 10 % = correct
```

## Where things are

| To… | Open |
|---|---|
| **Read the inference prompt** a model gets | `generated/inference_prompt_any.md` (also `_blender`, `_openusd`) |
| **Read the judge prompt** | `generated/judge_prompt.md` |
| **Change the inference prompt** | `inference_prompt_template.md`, then `python build_prompts.py build` |
| **Change the judge prompt** | `judge_prompt_template.md`, then `python build_prompts.py build` |
| See the prompt for one scene, filled in | `python build_prompts.py inference --variant any --scene path/to/scene.json` |
| See the judge prompt for one measurement | `python build_prompts.py judge --scene path/to/scene.json --query <query_id>` |

## Files

| File | What it is |
|---|---|
| `inference_prompt_template.md` | **The inference prompt's source. Edit this one.** One file for all three variants; marked blocks apply to some variants only (syntax in `build_prompts.py`). |
| `judge_prompt_template.md` | **The judge prompt's source. Edit this one.** |
| `build_prompts.py` | `build` regenerates everything in `generated/`. `inference` and `judge` print a prompt filled in for one scene or measurement. |
| `generated/` | **Generated from the templates. Read these; don't edit them** (the next build overwrites them). |
| `generated/inference_prompt_any.md` | The model may deliver OpenUSD, Blender `.blend` or glTF `.glb`. **The default** for new tasks (`r2s prepare`); planned for the final evaluation (Bryan, 2026-12-13, not final). |
| `generated/inference_prompt_blender.md`, `generated/inference_prompt_openusd.md` | The same prompt with the delivery format fixed to Blender or OpenUSD. |
| `generated/judge_prompt.md` | The judge, given one measurement phrase. **The default** (`r2s prepare`), and **the scoring method of the final evaluation**: the agent judge without marked images (Bryan, 2026-12-13). |
| `generated/judge_prompt_with_marks.md` | The same judge plus a set-of-mark image (`som.png`) that the phrase may refer to ("the gap between marks 1 and 2"). |
| `archive/` | No longer used, kept for the record: how round 2 was run by hand before the sandbox. |

Two helpers that go with the prompts are in `tools/` at the repo root: `normalize_video.py` makes the `input.mp4`
every model and judge uses, and `check_output.py` checks a model's `output/` against the format the inference prompt
asks for.

## Changing a prompt

1. Edit `inference_prompt_template.md` (or `judge_prompt_template.md`).
2. Run `python build_prompts.py build` and read the result in `generated/`.
3. Make the tasks again: `python -m r2s prepare <scene folder> --force` (in `sandbox/`). A task keeps the prompt it
   was made with, and its `task.json` records that prompt's hash, so runs on old tasks are not affected.

## Variables

**Inference prompt:** the only variable is `{RECONSTRUCTION_BOUND}`.
- It is filled from the scene's `scope` field, shown as "Reconstruction scope" in the registry, e.g. "the desk top and every object on it".
- The paths are fixed: `input.mp4` and `output/` in the run folder.

```
python build_prompts.py inference --variant blender --scene path/to/scene.json > prompt.md
python build_prompts.py inference --variant openusd --bound "the vase" --option up=vector > prompt.md
```

**Judge:** one measurement per run, in two versions.

| File | Inputs |
|---|---|
| `judge_prompt.md` | `{WHAT_TO_MEASURE}` only |
| `judge_prompt_with_marks.md` | `{WHAT_TO_MEASURE}` plus a set-of-mark image, `som.png`, next to `submission/` |

- **`{WHAT_TO_MEASURE}`:** one phrase saying exactly what to measure, with its unit and, if needed, the frame or moment.
  - Example: "the straight-line distance in cm from the tip of the pink tape measure's metal hook to the front-right top corner of the white battery pack".
  - It comes from the query's `what_to_measure` field. For older records without it, the phrase is composed from `definition`, `point_a`…`point_c`, `object`, `moment`, `frame_index` and `gt_unit`.
- **`som.png`:** a frame or photo with numbered marks that the phrase can refer to ("the gap between marks 1 and 2").
  - Save it as `som.png` in the judge's folder. With Codex, also attach it with `-i som.png`; Claude Code opens it from the folder.
  - The SoM version tells the judge to use it only to identify things, never to measure on it.
  - For pixel queries, don't put marks exactly on the GT points; the judge could match the marks instead of measuring.

The judge never sees `gt_value`, `gt_uncertainty`, `how_measured`, `evidence`, `why_hard` or the video. It reports `value` and `unit` in `result.json`, and the scorer converts units (mm/cm/m, mL/L, g/kg).

```
python build_prompts.py judge --scene path/to/scene.json --query yuzhou-s01-q3 > judge-prompt.md          # judge_prompt.md
python build_prompts.py judge --scene path/to/scene.json --query yuzhou-s01-q3 --som > judge-prompt.md    # judge_prompt_with_marks.md
python build_prompts.py judge --what "the gap in mm between the plug face (mark 1) and the socket face (mark 2)" --som
```
A query with a `som_image` field gets the SoM version automatically.

## Decisions

**Decided on 2026-11-03: use the defaults.**
- **Up direction:** origin and horizontal orientation are free, but one world axis must point up.
- **Tools:** open. Any software is allowed, including SfM, but no pretrained models or model weights (Bryan, 2026-12-12; downloads of them are also blocked in the sandbox). The Software section names exactly what the r2s-base image preinstalls (Bryan, 2026-12-13); anything else can be installed from PyPI.
- **Internet:** only for installs and docs, never for looking up the scene's products.

The other versions stay switchable for later tracks, for example `--option up=vector` and `--option tools=graphics`. There is no lookup track (Bryan, 2026-12-14: "no, for now"): a readable brand can replace perception, and opening the web reopens model-weight downloads. Its prompt wording was removed; it is in git history.

**Decided on 2026-12-14: a named part that was not modelled is located on the object (`parts=locate`).**
This is the intended way of measuring, not a lenient one (Bryan: "this is actually the intended way of measuring,
where we ask the model to parse the result"). The judge reads the submission as it is and finds the named part or
point on the object's geometry, for example the end of a tape measure for its hook tip, and reports `approximate`.
Earlier notes called this version "lenient".

| Version | A named part (hook, lid, plug) that was not modelled as its own entity |
|---|---|
| `parts=locate` (the rule; `judge_prompt.md`, `judge_prompt_with_marks.md`) | Located on the object's geometry; status `approximate` |
| `parts=strict` (not used; `--option parts=strict`) | Reported as `missing`, which counts as wrong |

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
