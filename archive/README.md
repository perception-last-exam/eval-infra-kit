# Archive

No longer used; kept for the record. Nothing in the repo reads these.

| Path | What it was |
|---|---|
| `earlier-rounds/tasks/` | The tasks of our earlier test rounds: 10 videos × Blender/OpenUSD (`recon-<video>-<variant>`), and experiment variants (`-n2x`: object name list; `-blender-neutralB`/`-neutralC`: prompt-neutrality test). Their prompts were frozen copies of round-2 prompts and later hand-patched; new tasks come from `r2s prepare` |
| `earlier-rounds/make_recon_tasks.py` | Made those tasks from frozen prompts on our server; replaced by `python -m r2s prepare` |
| `round2-drivers/` | The scripts that ran round 2 by hand (November 2026), before the sandbox: drivers, report builders |
| `DOCKER_HANDOFF.md` | The Docker back end's hand-off notes (December 2026); `sandbox/ALIGNMENT.md` replaced them |
| `registry-dashboard-v1.html` | The first, fuller version of the scene registry page |

`prompts/archive/` holds the old by-hand procedure for running the prompts.
