# Running the benchmark with Harbor

[Harbor](https://harborframework.com) (0.27.0) is the one way to run this benchmark, for outside labs and for us
(decided 2026-12-15). This folder holds everything needed on top of stock Harbor. Harbor's own code is never changed.

| File | What it is for |
|---|---|
| [`export.py`](export.py) | Turns an r2s task (`python -m r2s prepare`) into a Harbor task. The ground truth stays out. |
| [`r2s_harbor/docker_env.py`](r2s_harbor/docker_env.py) | `SaferDockerEnvironment`: Harbor's Docker environment with the gaps we measured closed. **Use this on Docker.** |
| [`r2s_harbor/env.py`](r2s_harbor/env.py) | `ApptainerEnvironment`: runs Harbor tasks on a server with Apptainer and no Docker (our H100). |
| [`r2s_harbor/agents.py`](r2s_harbor/agents.py) | Agent wrappers for subscription logins and for Antigravity without web search. |
| [`to_r2s_trial.py`](to_r2s_trial.py) | Turns a finished Harbor trial into an r2s trial, so that we can judge it against the private ground truth. |
| [`tests/`](tests/) | Unit tests (no Docker needed) and network-rule probes. |

## How a run works

```
 us                              lab (or us)                                   us
 ───────────────────────         ─────────────────────────────────────         ─────────────────────────────
 scene ─► r2s prepare ─► export  harbor run  (sealed container, 1 GPU)        to_r2s_trial.py ─► r2s judge
          (task + truth)  (no      agent watches input.mp4, builds the   ───►  one judge per question,
                          truth)   3D scene in /work/output                    compared with the ground truth
                                   verifier: output format check only          (within 10% = correct)
```

- The Harbor task holds the prompt, the video, the limits and the network allow-list. It never holds the ground truth.
- Harbor's own reward is only the **format check** (`format_ok` 1 or 0). The real score comes from central judging.
- Whoever runs the task sends back each trial's `artifacts/` folder and `result.json`.

## Quick start

### 1. Make and export a task (us)

```
cd sandbox
python -m r2s prepare ../examples/collected-scene/demo-yuzhou-s01 --out <r2s tasks>/demo-yuzhou-s01
cd ..
python harbor/export.py <r2s tasks>/demo-yuzhou-s01 --out <harbor tasks>/demo-yuzhou-s01 --image r2s-base:0.3.2
harbor lint <harbor tasks>/demo-yuzhou-s01
```

The base image is public: `ghcr.io/perception-last-exam/r2s-base:0.3.2`. For a release, pin it by digest:
`--image ghcr.io/perception-last-exam/r2s-base@sha256:8bec6354da95b2adc73cb304aa351bbc9242378e23cb9668e255f8398d1fe668`. Docker and cloud sandboxes then pull it
by themselves; no login is needed. `--cpu` exports a variant without a GPU.
`--gpu-type any` drops the H100 request, for internal tests on other cards ([Which GPU](#which-gpu)).

### 2a. Run it on Docker (outside labs, our Docker host)

```
pip install harbor==0.27.0
git clone https://github.com/perception-last-exam/eval-infra-kit
export PYTHONPATH=<kit>/harbor
harbor run -p <harbor task> -e r2s_harbor.docker_env:SaferDockerEnvironment --ek gpu=auto \
  -a codex -m openai/<model>
```

- With an API key, use Harbor's stock agents (`-a codex`, `-a claude-code`, ...).
- With a ChatGPT subscription login instead of an API key, add
  `--ae CODEX_FORCE_AUTH_JSON=1 --allow-agent-host chatgpt.com --allow-agent-host auth.openai.com`.
- `--ek gpu=auto` waits for a card that nobody is using. On a dedicated machine it can be left out.

### 2b. Run it on a cloud sandbox

Any Harbor environment with GPUs works (for example Modal, Prime Intellect, GKE), with Harbor's own options for that
service. Exported tasks ask for a 100 GB disk. If the service gives less, add `--override-storage-mb <size>`.
Our Docker add-ons do not apply there; the service's own isolation does.

### 2c. Run it on a server without Docker (Apptainer)

```
export HARBOR_TELEMETRY=off PYTHONPATH=<kit>/harbor
harbor run -p <harbor task> -e r2s_harbor.env:ApptainerEnvironment --ek auto_mounting=true \
  --ek image_map=r2s-base:0.3.2=<path>/r2s-base.sif --ek gpu=auto \
  -a r2s_harbor.agents:LimitWaitCodex -m openai/<model> --ak version=<pinned Codex version> \
  --ae CODEX_FORCE_AUTH_JSON=1 --allow-agent-host chatgpt.com --allow-agent-host auth.openai.com
```

### 3. Judge the returned runs (us)

```
python harbor/to_r2s_trial.py <harbor trial dir> --task <r2s tasks>/demo-yuzhou-s01 --out <central>/<run>
cd sandbox
python -m r2s judge <central>/<run> --agent codex --model <judge model> --image <pinned judge image> --image-id <id>
```

Published scores use one judge: `--agent codex --model gpt-6.2-sol --effort high`. For internal testing we also run a
second judge (`--agent claude-code --model claude-opus-5-5 --effort high`) on the same trial, and a question where the two
disagree on pass/fail is a candidate for replacement.

`to_r2s_trial.py` reads only `artifacts/work/output`. It copies regular files and keeps links as links, and r2s's
collect step then skips links and special files and caps the size. Everything a lab sends is treated as untrusted.

### 4. Leaderboard rows (us)

```
python harbor/leaderboard.py <central> --json board.json --md board.md
```

One row per agent, model and effort: accuracy for measurements, objects and scenes, then trials, tokens, cost, cost
per trial, mean trial time, and the judge's cost. See "Tokens and cost".

## Agents

| `-a` | Login | What it adds |
|---|---|---|
| `codex`, `claude-code`, ... | API key | Harbor's stock agents, unchanged |
| `r2s_harbor.agents:LimitWaitCodex` | ChatGPT subscription | Waits out a usage limit and resumes the same session |
| `r2s_harbor.agents:LimitWaitClaudeCode` | Claude subscription | The same, for Claude Code |
| `r2s_harbor.agents:AntigravityLogin` | Google sign-in | Antigravity with its web search and browser tools refused, and priced |
| `r2s_harbor.agents:AntigravityNoWeb` | API key | Antigravity with its web search tools refused, and priced |

**Antigravity flags.**
- Give the model without a provider prefix: `-m gemini-4-carbon-high`, not `google/gemini-4-carbon-high`. Harbor passes
  the name to agy as written, and agy rejects the prefixed name ("is not recognized as a known model").
- With `AntigravityLogin`, also pass `--skip-credential-checks`. Harbor's start-up check otherwise stops the run for want
  of a Google API key, which this agent does not use: it uses the host's Google sign-in.

Agents run the way Harbor runs them: as root, with their own sandboxes off. The container is the sandbox.
`R2S_HARBOR_ACTIVE_S` caps the working time of the limit-waiting agents; `R2S_HARBOR_MAX_LIMIT_WAITS` caps how many
times they wait.

## Tokens and cost

Counted the way the [Terminal-Bench 4.1 leaderboard](https://www.tbench.ai) counts them. Its columns are rank, model,
agent, resolution rate, cost and tokens, and its rows are Harbor runs.

**1. Each trial, from the agent's own logs.** After the run, Harbor's adapter for the agent reads the usage the CLI
logged for every model call and fills `agent_result` in the trial's `result.json`:

| Field | Meaning |
|---|---|
| `n_input_tokens` | input tokens, cache reads included |
| `n_cache_tokens` | cache reads |
| `n_output_tokens` | output tokens, thinking included. Providers bill thinking as output and report its count even when they hide the text |
| `cost_usd` | those tokens at list prices |

| Agent | Usage read from | Cost |
|---|---|---|
| Codex | the `token_count` events in its session file, one per model call | each call priced at its own size (a call over 272k tokens pays the long-context rate), then summed |
| Claude Code | per-message usage in its session file, and its final `result` line | Claude Code's own `total_cost_usd`; if absent, each message priced |
| Antigravity | the per-step `usage` blocks in agy's stream-json log (its `thinking_tokens` lie inside `output_tokens`) | totals at the model's rates |

**2. Prices.** List prices from LiteLLM's price table, as Harbor uses them. LiteLLM downloads that table when it starts,
and when the download fails it falls back to the copy in the package. In litellm 1.111.1 that copy has no GPT-6.x
models, so the Codex cost comes out empty. Our package therefore turns the download off and loads
[`prices.json`](prices.json): LiteLLM's entries for the models we run, read 2026-12-17. Every run that uses an
`r2s_harbor` environment or agent is priced from it, stock `codex` and `claude-code` included. A run on a subscription is
billed differently: its cost is what the same tokens would cost through the API.

Our agents also fix two gaps in Harbor 0.27.0:
- **Antigravity runs are priced.** agy names the model with its thinking level (`gemini-4-carbon-high`), which LiteLLM
  lists as `gemini/gemini-4-carbon`. Harbor looks up the full name, finds nothing, and leaves the cost empty.
- **Usage-limit resumes are counted.** After a resume, Antigravity's earlier stream logs are counted too. A step
  repeated with the same usage counts once. Codex needed no fix: `codex exec resume` writes to the same session file and carries the running total over
  (checked 2026-12-17: 11,547 + 12,393 = 23,940 input tokens, and Harbor read 23,940).

Each trial records the price table and its limit waits in `agent_result.metadata.r2s_usage`.

**3. Rows.** `leaderboard.py` sums trials the way Terminal-Bench's `compute_resource_metrics` does
(`leaderboard/src/leaderboard/core/metrics.py` in harbor-framework/terminal-bench):
- Tokens = input + output (cache reads are already part of input).
- Cost = the sum of the trials' `cost_usd`.
- Every trial that ran counts, judged or not.

On 11 judged trials it gives the same totals as Terminal-Bench's own function, to the token and the cent.

What differs from Terminal-Bench:
- **Accuracy.** Three levels instead of a resolution rate. Each is the mean over judged trials. The 95% interval uses
  Terminal-Bench's per-task formula with the scene as the task, and appears only when every scene has two or more
  trials (Terminal-Bench requires five).
- **Missing costs.** A trial whose cost Harbor left empty, such as an Antigravity run made before this fix, is priced
  from its totals and marked `repriced`.
- **Judging cost.** Reported in its own column: it is what scoring costs us, not what the agent spent.

[BenchCAD](https://benchcad.com) 2.1 counts the same quantities in its own harness:
- Each request is priced from a pinned `prices.json` with long-context tiers.
- Only exact model ids are priced; any other id is reported as "price unknown".
- Its track for labs' own agents counts output tokens at a metering proxy, to enforce a 500k-token budget.

The r2s sandbox has the same kind of meter (`sandbox/r2s/meter.py`, API-key runs). Harbor runs have no token budget.

## What every run is held to

**Network, by phase.**
- Setup is public, so an installed agent can download itself.
- During the agent phase only the allow-list is reachable: PyPI, GitHub, Blender's downloads, plus the agent's model
  host. Hugging Face and other model-weight hosts are refused.
- The verifier gets no network at all.
- At every switch between phases, every process the agent started is stopped, daemons included.

**Limits** (from the task): 16 CPUs, 64 GB memory, 100 GB disk, one GPU (an H100 80 GB for official runs), 6 hours
of agent time.

**Disk is generous on purpose.** The limit only stops a runaway writer before it fills a shared machine. It is never
part of the challenge; real runs used up to about 25 GB. A trial stopped for disk ends with
`StorageLimitExceededError` (over the task's limit) or `HostDiskLowError` (the disk under it has less than
`host_free_mb` free). Harbor still records a reward for such a trial. Ignore it: `to_r2s_trial.py` marks the trial as
stopped for disk and `r2s judge` scores nothing for it. Run it again with a larger `--override-storage-mb`, or once
there is room. pip keeps no download cache (`ENV PIP_NO_CACHE_DIR=1` in the exported image).

**GPU.** With `gpu=auto` a trial takes only a card with no process on it, and locks it until the trial ends. Inside,
the container sees that one card, as index 0.

### Which GPU

- **Official runs: one NVIDIA H100 80 GB per trial.** Report official results from H100 runs only.
- **Internal testing: other NVIDIA cards are fine**, for example A6000, A100 or L40S.
- Why one card type: render speed differs by card, so the same 6 hours buy different amounts of work. On the same
  scenes, EEVEE ran 2.6 to 6.8 times slower on an H100 than on an A6000, and Cycles 1.2 to 1.3 times faster.
- The exported `task.toml` asks for the card: `gpu_types = ["H100"]`. Cloud environments that choose the card from
  it (Modal, GKE, Daytona) start an H100.
- Docker and Apptainer cannot choose a card type: Docker logs that it ignores `gpu_types`, Apptainer ignores it
  silently. On your own machine, pick the card yourself (`--ek gpu=N`).
- For a cloud test on another card, export with `--gpu-type any` (no `gpu_types` line).

**Output.** The artifact is the whole `/work/output`. Files are copied one by one, and members that would land
outside the target (links pointing out, absolute paths, devices) are skipped without losing the rest.

## What the exported task contains

| From the r2s task | In the Harbor task |
|---|---|
| Inference prompt | `instruction.md`, byte for byte |
| Base image and video | `environment/Dockerfile`: `FROM` the base image, the video copied to `/work` |
| Limits | `task.toml` `[environment]` (`cpus`, `memory_mb`, `storage_mb`, `gpus`, `gpu_types`) and `[agent] timeout_sec` |
| Network profile "installs" | `[agent] network_mode = "allowlist"` with the same hosts |
| Output-format check | `tests/`: a separate verifier image without network; reward `format_ok` in `/logs/verifier/reward.json` |
| Ground truth and judge | Not exported. Run by us with `to_r2s_trial.py` and `r2s judge` |

`--solution <output dir>` ships a stored reconstruction as Harbor's oracle, for pipeline tests only. Never publish
one.

## Environment options (`--ek name=value`)

`SaferDockerEnvironment`:

| Option | Default | Meaning |
|---|---|---|
| `gpu` | Harbor's choice (the first card) | `N`, `N,M` or `auto` (a card with no process at two looks, locked per trial) |
| `gpu_quiet_s`, `gpu_wait_s`, `gpu_max_used_mb` | 30, 7200, 500 | How `auto` decides that a card is empty, and how long it waits |
| `pids_limit` | 16384 | Process limit of the agent's container |
| `storage_quota` | `auto` | A hard disk quota where Docker supports one (overlay2 on xfs with `pquota`, btrfs, zfs); `off`: watch only |
| `storage_check_s` | 30 | Longest gap between disk checks; checks come sooner near the limit |
| `host_free_mb` | 3000 | Stop the trial before Docker's disk has less free than this |
| `kill_leftovers` | true | Stop the agent's processes at every network-policy switch |

`ApptainerEnvironment` (`image_map`, `gpu` and `scratch_root` can also come from `R2S_HARBOR_IMAGE_MAP`,
`R2S_HARBOR_GPU` and `R2S_HARBOR_SCRATCH_ROOT`):

| Option | Default | Meaning |
|---|---|---|
| `image_map` | none | `ref=/path/a.sif;...`: the `.sif` file for each Dockerfile `FROM` |
| `image_cache` | none | Where `apptainer pull` puts images that are not mapped |
| `gpu` | none | A host GPU index, or `auto` |
| `scratch_root` | the trial's folder | Where the container's writable layer and `/tmp` live. Keep it on disk: in `/dev/shm` every file also counts as memory |
| `storage_mode` | `watch` | `watch`: a folder checked as it fills. `image`: a fixed-size ext3 layer, an exact limit but 6-9x slower for small files |
| `storage_check_s` | 30 | Longest gap between disk checks |
| `host_free_mb` | 3000 | Stop the trial before the disk holding it has less free than this |
| `keep_scratch` | false | Keep the writable layer after the trial |
| `kill_leftovers` | true | Stop the agent's processes at every network-policy switch |

## Why the add-ons exist

Stock Harbor on Docker, measured on 2026-12-15, and what `SaferDockerEnvironment` does instead:

| Stock Harbor on Docker | `SaferDockerEnvironment` |
|---|---|
| DNS and ping reach the internet in the no-network phase | ICMP dropped in the allow-list and no-network phases; nothing answers DNS in no-network |
| DNS answers any name in the allow-list phase, so data can leave as DNS queries | DNS answers only names on the allow-list, whatever port is used ([`sidecar/`](r2s_harbor/sidecar)) |
| No process limit; `storage_mb` ignored | `pids_limit`; disk quota where possible, otherwise the disk is watched and the trial stopped over the limit |
| The agent's processes keep running into collection and the verifier | Stopped at every network-policy switch |
| `gpus = 1` takes the first card, even a busy one | `gpu=auto` takes only an empty card |
| One link pointing out of `output/` loses every file after it | Bad members skipped one by one |
| A killed Harbor leaves its containers running | `docker_watchdog.py` removes them |

Harbor's own `singularity` environment cannot run these tasks at all: no per-phase network rules, no GPU, a prebuilt
image only, and a 600 s cap on every agent command. `ApptainerEnvironment` adds all four.

## Tested

- **Docker** (A6000 host, Docker 25.0.3, 2026-12-15): DNS allow-list (pypi.org answered; huggingface.co, made-up names
  and 8.8.8.8 refused; Docker's resolver ports probed directly, still filtered), nothing answers in the no-network
  phase, the disk watcher, leftover processes stopped, `pids_limit`, empty-GPU choice, clean-up after `kill -9` of
  Harbor, one real Codex run.
- **Apptainer** (H100, 2026-12-15): isolation, network per phase, CPU, memory and disk limits, commands longer than
  10 minutes, 2 GB outputs, Codex, Claude Code and Antigravity, regrade, clean-up after a killed run. Attack checks
  with a root "agent" inside: rewriting the network policy, leaving daemons behind, filling the disk, reaching other
  GPUs, `mount` and `ptrace`, replacing the command socket. Every one was stopped.
- **Disk rules** (2026-12-15): a 3 GB write with `storage_mb = 2000` stopped at 2,056 MB; a `host_free_mb` above the
  free space stopped with `HostDiskLowError`; both converted trials were left unscored by `r2s judge`.
- Unit tests, no Docker needed:
  ```
  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_docker_env.py    # also test_disk, test_env_gpu,
                                                                                # test_limit_wait, test_agents_noweb,
                                                                                # test_usage
  ```
  Network rules on a real kernel: `harbor/tests/sidecar_probe/run.sh` and `run_dns.sh`.

The item-by-item record of both servers is in [`sandbox/ALIGNMENT.md`](../sandbox/ALIGNMENT.md).

## Known limits

- **No cloud service has been tested yet.** Modal gives every sandbox a fixed 512 GiB disk and ignores `storage_mb`.
  Daytona allows 10 GiB per sandbox until support raises it. Runloop, E2B and boxd have no GPUs in Harbor.
- **The disk limit is checked on a timer.** Writes can overshoot it a little (56 MB on Apptainer, about 600 MB on
  Docker in tests). An exact limit needs a disk quota on Docker or `storage_mode=image` on Apptainer.
- **Resume restarts a trial from zero** after a crash. Harbor has no way to continue an agent's session.
- **Claude Code's cost after a usage-limit resume is untested.** Tokens come from the session file, which the resumed
  session extends. The cost comes from the last `result` line, and it is untested whether that line includes the
  earlier attempts. Such trials are marked in `metadata.r2s_usage.cost`. No Harbor run has hit a usage limit yet.
- **Labs' results are self-reported.** A trial reported as stopped for disk is not scored, so it has to be run again
  before the lab's results are complete.
- The Docker add-on's newest checks (`HostDiskLowError`, pip's cache off) are unit-tested and await a live test on
  Docker.
