# Round 2: running the prompts by hand (archived)

Not used any more. This is how round 2 was run in November 2026, before the evaluation sandbox existed. The agents ran directly on the machine, and Claude Code ran with `bypassPermissions`. Runs now go through the sandbox (`sandbox/README.md`).

The files named below have since moved: `normalize_video.py` and `check_output.py` are in `tools/` at the repo root, `prompts.py` is `prompts/build_prompts.py`, and `judge.md` / `judge-som.md` are `prompts/generated/judge_prompt.md` / `judge_prompt_with_marks.md`.

## Running it (no sandbox this round)

1. **Make `input.mp4`.**
   - Run `python normalize_video.py IMG_1234.MOV input.mp4`.
   - It applies the rotation flag, sets a constant frame rate, tone-maps HDR to SDR, and drops audio, GPS and all other metadata.
   - Pick every query's `frame_index` on this file, not on the MOV.
   - It needs ffmpeg 5.1 or newer, built with zscale; static builds and Homebrew both have it.
2. **Make one fresh folder per attempt**, containing only `input.mp4`. Keep `scene.json` and the GT anywhere the agent won't look.
3. **Run the solver from inside that folder.**
   - Codex:
     ```
     codex exec --json --skip-git-repo-check -s workspace-write -c sandbox_workspace_write.network_access=true \
       -m gpt-6.1-sol -c model_reasoning_effort=max -o ../solver.last.md "$(cat ../prompt.md)" > ../solver.jsonl
     ```
     The workspace-write sandbox only lets it write inside the folder, and turning network on allows `pip install`.
   - Claude Code:
     ```
     claude -p "$(cat ../prompt.md)" --model claude-opus-5-5 --effort max --disallowedTools WebSearch WebFetch \
       --permission-mode bypassPermissions --output-format stream-json --verbose > ../solver.jsonl
     ```
     `bypassPermissions` runs every command without asking. Use it only on a machine or account with nothing you would mind it touching.
   - Keep the `.jsonl` trajectory next to the attempt.
   - Check the format with `python check_output.py output --video input.mp4`. This needs `blender` for `.blend` and `usd-core` for USD.
4. **Run the judge for each query.**
   - Make a fresh folder containing only `submission/` (a copy of the solver's `output/`). Run `judge.md` from there with the same commands.
   - For the SoM version, also put the image in that folder as `som.png`, run `judge-som.md`, and add `-i som.png` for Codex.
   - It writes `result.json` and ends with `VALUE: <number> <unit>`.
   - Running the judge 3 times and taking the median is safer. If the three runs disagree by more than 2.5 %, the query's wording is ambiguous: reword it.
5. **Score.**
   - Relative error is `|value − gt_value| / |gt_value|`. It is correct if ≤ 0.10; 5 % and 20 % can also be reported.
   - A result marked `missing` or `invalid` counts as wrong.
   - Record each result in the scene's `results` list with `prompt_version` set to e.g. `r2-blender-v1`.
