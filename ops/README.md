# Lab server operations

Scripts for our own batch runs on the lab's shared GPU server. **Not needed to run an evaluation**; collaborators
can ignore this folder. They work on the sandbox folder named by `$R2S_HOME` (default `../sandbox`).

| Script | What it does |
|---|---|
| `recon_lane.sh` | Runs tasks named `recon-<video>-<variant>` (under `$TASKS`, default `tasks`) one after another on one empty GPU, continuing stopped runs |
| `recon_status.py` | One line per trial of a job: state, attempts, active time, disk, last event |
| `recon_prune.py` | Deletes the packages a finished run downloaded into its work folder |
| `gpu_intruders.py` | Lists other users' processes on the GPUs a job is using |
| `disk_guard.sh` | Stops a job's runners when free disk falls below a threshold |
| `archive_job.sh`, `move_job.sh` | Pack finished trials into one tar each, or move them, to another disk |
| `page_stage.sh` | Makes contact sheets of a job's renders for the results page |

Example: `R2S_HOME=/path/to/sandbox python3 ops/recon_status.py <job>`.
