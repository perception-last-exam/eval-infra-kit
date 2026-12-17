# How to run

Needs Docker, Python 3.12 with `mujoco==3.12 isaacsim==6.2 harbor==0.28 trimesh scipy opencv-python usd-core`, and an RTX GPU for Isaac Sim. Run the commands from `robotic_data/`.

Two things are not in git. Put the input video at `data/input/input.mp4` and the ground truth files in `data/groundtruth/`.

**Run an agent and score its scene.** MuJoCo and Isaac Sim are separate tracks, with their own task, runs and scores.

```bash
python eval/run.py --engine mujoco --agent codex --model gpt-6.3-astra --minutes 30
python eval/run.py --engine isaac  --agent codex --model gpt-6.3-astra --minutes 30
```

Codex uses `OPENAI_API_KEY` or your `codex login`. For `--agent claude-code`, set `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`.

Results are in `runs/<engine>/<model>-<time>/`: the score in `report/report.md`, the scene in `output/`, time and tokens in `run.json`, the agent's log in `harbor/`.

**Score an existing scene**

```bash
python eval/score.py <folder with scene.xml or scene.usda> --out <report folder>
```

Choose the GPU for Isaac Sim with `CUDA_VISIBLE_DEVICES=<n>`.
