# eval-infra-kit

Tools to evaluate AI models on real-world scenes. A model watches a phone video of a scene and rebuilds it in 3D; a
judge then measures the rebuilt scene, and each measurement is compared with what the collector measured in the real
world (correct within 10%).

## Start here

| I want to… | Open |
|---|---|
| Read what the model is told (the inference prompt) | [`prompts/generated/inference_prompt_any.md`](prompts/generated/inference_prompt_any.md) |
| Read what the judge is told (the judge prompt) | [`prompts/generated/judge_prompt.md`](prompts/generated/judge_prompt.md) |
| Change either prompt | [`prompts/inference_prompt_template.md`](prompts/inference_prompt_template.md), [`prompts/judge_prompt_template.md`](prompts/judge_prompt_template.md) ([how](prompts/README.md#changing-a-prompt)) |
| Collect a scene (what to record and measure) | [`docs/data-format.md`](docs/data-format.md) |
| Evaluate a model on my scene | [`sandbox/README.md`](sandbox/README.md#quick-start) |
| See a complete example | [`examples/`](examples/README.md) |

## How an evaluation runs

```
your scene folder: scene.json (scope, measurements, ground truth) + the phone video
    │  python -m r2s prepare <scene folder>                         (in sandbox/)
    ▼
task folder: the inference prompt with your scope, the normalised video, your measurements (hidden from the model)
    │  python -m r2s run --task <task folder> --agent codex|claude-code|antigravity --model <model>
    ▼
trial folder: the model's 3D scene (output/), a format check, logs, usage
    │  python -m r2s judge <trial folder> --agent <judge agent> --model <judge model>
    ▼
scores.json: each measurement right or wrong, plus per group and per scene
```

The model and the judge each run in their own locked-down container. The model sees only the video and the prompt;
the judge sees only the model's output and one measurement phrase; neither sees the ground truth.

## Folders

| Folder | What is in it |
|---|---|
| [`prompts/`](prompts/README.md) | The inference and judge prompt templates, the prompts generated from them, and the builder |
| [`docs/`](docs/) | `data-format.md`: what a scene record holds. `DESIGN.md`: the original design notes (November 2026) |
| [`examples/`](examples/README.md) | One collected scene and the task `prepare` made from it |
| [`sandbox/`](sandbox/README.md) | The evaluation runner (`r2s`): prepare, run, judge; the container image; tests |
| [`tools/`](tools/) | `normalize_video.py` (phone video to `input.mp4`) and `check_output.py` (checks a model's output format) |
| [`registry/`](registry/README.md) | The scene registry page collectors fill in |
| [`ops/`](ops/README.md) | Scripts for our lab server's batch runs. Not needed to run an evaluation |
| [`archive/`](archive/README.md) | No longer used, kept for the record |

## Requirements

- Linux with an NVIDIA GPU (Blender and CUDA work inside the container).
  - **Official runs: one NVIDIA H100 80 GB per trial.** Report official results from H100 runs only.
  - **Internal testing: other NVIDIA cards are fine**, for example A6000, A100 or L40S.
  - Render speed differs by card, so results from other cards are not comparable with official ones
    ([details](harbor/README.md#which-gpu)).
- Python 3.10 or newer on the host (tested with 3.12; the runner uses the standard library only).
- Apptainer (tested 1.5.4) or Docker (tested 25.0.3), and the image built from `sandbox/image/` (see
  [`sandbox/README.md`](sandbox/README.md#building-the-image)).
- The agent CLI you evaluate, logged in on the host: Codex, Claude Code or Antigravity
  ([subscription logins](sandbox/README.md#subscription-logins)).
