# Evaluation sandbox (r2s)

The runner that evaluates a model on one task. It runs the model's agent CLI (Codex, Claude Code, Antigravity) in a
locked-down container, collects and checks what it built, and runs the judge that measures it. Apptainer and Docker
back ends; the model and the judge can both run on subscription logins, so no API key is needed. Python standard
library only.

## Quick start

From this folder, with the image built (see "Building the image") and the agent CLI logged in on the host:

```
# 1. Make a task from a collected scene: a folder with scene.json and its video (../docs/data-format.md).
python -m r2s prepare ../examples/collected-scene/demo-yuzhou-s01
#    -> tasks/demo-yuzhou-s01-any/

# 2. Run a model on it. The trial folder (logs, outputs, result.json) is printed at the end.
python -m r2s run --task tasks/demo-yuzhou-s01-any --agent codex --model gpt-6.3-astra --effort high

# 3. Measure the result with the judge and score it against the ground truth.
python -m r2s judge jobs/adhoc/<trial folder> --agent codex --model gpt-6-luna
```

To check a new machine in a few minutes, run the small test task: `python -m r2s run --task tests/tasks/smoke-table
--agent codex --model gpt-6-luna --effort low` (a table built from a written spec; the reference solution scores 13 of 13).

On Docker, add `--backend docker` (or set `R2S_BACKEND=docker`) and name the image with `--image` or `R2S_IMAGE`.

## What `prepare` writes

`python -m r2s prepare <scene folder> [--variant any|blender|openusd]` makes `tasks/<scene_id>-<variant>/`:

| File | What it is | Who sees it |
|---|---|---|
| `instruction.md` | The inference prompt (`prompts/generated/inference_prompt_<variant>.md`), the same for every scene | The model |
| `input/input.mp4` | The video, normalised by `tools/normalize_video.py` inside the image | The model (at `/task`) |
| `input.sha256` | The input's hash; a changed input makes a run `invalid` | The runner |
| `verifier/` | The output-format check (`tools/check_output.py`) | The verifier container |
| `judge_prompt.md` | The judge prompt (`prompts/generated/judge_prompt.md`, no set-of-mark image) | Each judge, with one measurement filled in |
| `gt/queries.json` | Each measurement: the phrase the judge gets, the ground truth, the unit, the error bound (default 10%) | The scorer only |
| `task.json` | Limits, network, GPU, and the hash of every file above with where it came from | The runner |

The default variant `any` lets the model deliver OpenUSD, `.blend` or `.glb`. `--limits '{"wall_clock_s": 3600}'`
changes the limits (default 6 h, 16 CPUs, 64 GB, 100 GB disk, one GPU). The model never sees `gt/`.

**Disk is generous on purpose.** The disk limit only stops a runaway writer before it harms the machine; it is
never part of the challenge (Bryan, 2026-12-15). Real runs used up to about 25 GB. A run stopped for disk, by its
own limit (`disk_limit`) or because the shared disk was nearly full (`host_disk_low`), is not scored: its numbers
are kept aside as provisional and `r2s judge` judges nothing. Continue it in the same session with
`r2s resume <trial> --disk-mb <more>` (or once the disk has room). pip keeps no download cache in the container.

## What one trial does

1. **Stage.** Checks the task's input files against `input.sha256`. Creates a trial folder.
2. **Agent container.** Starts the agent CLI, as shipped, in an Apptainer container that has:
   - `/task` read-only (the inputs) and `/work` (its working folder);
   - no network of its own; its only way out is an allow-list proxy that logs every request;
   - only the variables the runner sets; nothing from the host environment;
   - memory, CPU and process limits; one GPU.
3. **Watch.** Stops the container at the time limit or the disk limit. If the agent hits a usage limit, waits for the reset and resumes the same session.
4. **Collect.** Copies the declared outputs out of `/work`: regular files only, with sha256. Links and special files are skipped and listed.
5. **Verify.** Starts a second container the agent never saw: no network, the copy at `/submission` read-only, private ground truth at `/gt`. It writes `/out/result.json`.
6. **Record.** Writes one row (`result.json`, also appended to the job's `results.jsonl`).

`python -m r2s resume <trial folder>` continues an interrupted trial in the same agent session.
`python -m r2s verify <trial folder>` collects and scores again without running the agent.

## Evaluation: two ways

**Script verifier** (step 5 above). Plain code in a no-network container. No model, fully repeatable. Use it for anything code can measure.

**Agent judge.** For measurements that need a model to find the right object. It runs on a subscription login like the solver:

```
python -m r2s judge <trial folder> --agent codex --model gpt-6-luna --parallel 4
python -m r2s judge <trial folder> --agent claude-code --model claude-haiku-5-5 --parallel 4
```

- One judge run answers one question, in its own container.
- It sees the submission read-only at `/work/submission` and the question. It never sees the expected value, the other questions or the solver's working files.
- Its only network access is its own model host.
- It writes `result.json` with a value and a unit. The comparison with the private expected values happens afterwards, in plain code outside any container.
- Questions live in a private file named in `task.json` (`judge.queries`): `id`, `group`, `what_to_measure`, `expected`, `unit`, `error_bound` (`"5%"`, `"10%"`, `"exact"` or `"abs:X"`).
- Scores are reported at three levels: single measurements, groups (every measurement of a group correct), and the whole scene.
- "Object missing from the reconstruction" counts as wrong. A judge that crashes or leaves no answer is **pending**, to be judged again; it never counts against the reconstruction.
- Results go to `<trial>/judge/<agent>-<model>/scores.json`, so several judges can score the same trial side by side.
- **Model and effort:** the model is not fixed; `--effort` defaults to `high` (Bryan, 2026-12-14).
- **How many judges** (Bryan, 2026-12-16). Published scores come from one judge: `--agent codex --model gpt-6.2-sol --effort high`. Internal tests run more than one judge on the same trial (for example also `--agent claude-code --model claude-opus-5-5 --effort high`). A question where the judges disagree on pass/fail is a candidate for replacement: it is probably worded ambiguously or hard to measure.
- **One pinned judge image for final scoring** (Bryan, 2026-12-14). By default each judge starts in the solver's image. For final scores, choose one image, record its ID once, and pass that fixed ID on every call:
  ```
  # record once. Apptainer: the sha256 of the .sif. Docker: the image ID that `docker image inspect` prints
  # (for the public 0.3.2 image on our Docker host: sha256:9f98c1fab92c2f38055a5eb380c4b2cf68800902a1eca3bb51f08febdef14e8f)
  sha256sum image/<judge image>.sif
  docker image inspect --format '{{.Id}}' r2s-base:0.3.2

  export R2S_JUDGE_IMAGE=image/<judge image>.sif            # Docker: r2s-base:0.3.2
  export R2S_JUDGE_IMAGE_ID=<the 64-hex ID recorded above>
  python -m r2s judge <trial folder> --agent codex --model <model>
  ```
  `--image` and `--image-id` do the same for one call. With a pin, the judge refuses to start unless the image's ID is exactly the pin (the full 64 hex characters; a `.sif` is hashed fresh, and Docker judges start from the ID, so a moved tag changes nothing). `scores.json` records `judge.image`, `judge.image_id`, `judge.image_pinned` and the solver's image ID, and every measurement records the image its judge ran in. A label folder never mixes images: answers kept from another image are refused until you judge again with `--force` or use a new `--label`.

The judge prompt is `prompts/generated/judge_prompt.md` (repo root), copied into the task folder by `r2s prepare`.

## Result states

- `scored`: the verifier gave a score from 0 to 1.
- `no_submission`: the agent left nothing to score. Counts as 0.
- `pending`: no valid score. The verifier failed, or the agent ended on an error it did not get past. The numbers are kept under `provisional` but do not count. A pending trial must be run again; it is never dropped silently.

- `invalid`: the task itself is broken (an input that does not match `input.sha256`, a missing prompt or input). Not counted, and `r2s resume` does not retry it; the command exits with code 4.

A trial stopped by the time or disk limit is scored on what exists at that point.

## Subscription logins

| Agent | How the login gets in | Notes |
|---|---|---|
| Codex, ChatGPT plan | A copy of `~/.codex/auth.json` goes into the trial's `CODEX_HOME` and is removed when the trial ends. | Refused if the login is older than 7.5 days: Codex refreshes at about 8 days, and a refresh inside the container would leave the host copy stale. Run any `codex` command on the host first. If a refresh happens anyway, the new login is copied back to the host with a backup. |
| Claude Code, Claude plan | A token from `claude setup-token`, read from `CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_OAUTH_TOKEN` or `CLAUDE_OAuth_token` in the environment, or from `~/.config/r2s/claude_oauth_token` (mode 600). | The token is passed in the container's environment and written nowhere. The host login file (`~/.claude/.credentials.json`) is never read. |
| Antigravity (Gemini), Google login | A copy of `~/.gemini/antigravity-cli/antigravity-oauth-token` in the trial home, removed when the trial ends. Its own proxy reaches the host allow-list proxy through `incontainer/gateway.py` (`R2S_GATEWAY=1`). | Apptainer only so far. |


API keys also work (`--auth api-key`; `CODEX_API_KEY`/`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `ANTHROPIC_WORKSPACE_ID` for organisation keys). With an output-token budget (`limits.output_tokens`) the run is metered: the key stays on the host and the meter adds it (see "Token meter").

**The container is the isolation boundary** (Bryan, 2026-12-14), as in Harbor and inspect_swe. The agents' own command sandboxes are off by default:
- Codex runs with `sandbox_mode = "danger-full-access"` (approvals were already `never`).
- Antigravity runs with `--dangerously-skip-permissions` instead of `--sandbox`, so no in-container gateway is needed.
- Claude Code runs with `--permission-mode bypassPermissions` and `IS_SANDBOX=1`, as Harbor and Terminal-Bench 4.1 run it (`permission_mode` in `--agent-cfg` picks another mode, e.g. `auto`). Its web tools stay denied: deny rules apply in that mode too.

Keeping an agent's own sandbox on needs user namespaces and mounts inside the container. Stock Docker, Kubernetes ("baseline" Pod Security) and Harbor do not allow them, so most labs could not reproduce it. `--agent-cfg '{"own_sandbox": true}'` still brings it back where the back end lets it nest (test `t_codex_inner_sandbox`).

Checked with real agents (2026-12-14): Antigravity (Gemini 4 Carbon, Low) without its sandbox: web search refused by our hook, PyPI reached, example.com refused. The Claude Code and Codex stub tests run in the new modes.

With its sandbox off, an agent's commands can write its own state folder. The runner therefore writes the files that set the agent's rules before every attempt, resumes included: Codex's `config.toml`, and Antigravity's settings and web-tool hooks. An edit never carries over and is counted in the row (`auth_note.config_edited_by_agent`; test `t_codex_config_tamper`).

The container still keeps the image and `/task` read-only (test `t_codex_stub`), and the network still goes only through the allow-list proxy.

What each agent's own commands can see of its login, checked inside the sandbox:

- **Claude Code** does not pass the subscription token to the commands it runs. (An API key is passed on, so prefer the token.)
- **Codex** needs its login as a file, and its commands can read that file.
- **Antigravity**, with its sandbox off (the default), lets its commands read its login file too; its sandbox used to hide it.

After every trial the runner checks that the exact credential values it handed over appear in no kept file (`credential_leaks` in the row), and counts token-shaped strings in logs and outputs (`secrets_in_logs`).

## What is taken from BenchCAD 2.1

- The agent sees `/task` read-only and works in `/work`.
- Network goes through one gate outside the container, and everything else is unreachable.
- The verifier is a separate container with no network. It never runs what the agent wrote, and it copies the output in without following links.
- No-submission is 0; infrastructure failures are pending, not 0.
- Every row carries digests: image, sandbox code, task, verifier.
- The tests include outputs that try to get a score without doing the task, a reference solution that must score full marks, and a no-op that must score 0.

Also taken (2026-12-02): the metering proxy that enforces one output-token budget at the model API, for API-key runs. See "Token meter".

## What is enforced, and what is not

Enforced (each has a test):

- Host files are not visible. The image, `/task` and the runner's scripts are read-only.
- No direct internet, no DNS, no access to host ports. Only allow-listed HTTPS hosts through the proxy; IP addresses, other ports, look-alike domains and plain HTTP are refused. Refusals are logged.
- Memory, CPU and process limits (kernel cgroups). Time and disk limits (runner watchdog).
- Everything in the container dies when it stops, detached processes included.
- The agent cannot reach the ground truth, the verifier, other trials, or the request log.
- A judge cannot change the submission it measures.

Not enforced:

- **GPU choice (Apptainer).** `CUDA_VISIBLE_DEVICES` is set, and Blender then sees one GPU. A process that clears the variable can use the others. The Docker back end enforces it with `--gpus device=N`.
- **The agent can read its own login token.** A subscription CLI has to hold it. With the `installs` network profile some public hosts are reachable. For leaderboard runs, prefer the `model` profile or API keys.
- **Folder names leak.** `/proc/self/mountinfo` shows the host path of `/task`. The files next to it are not reachable. Keep ground truth outside the task folder if the name matters.
- **Disk is a watchdog, not a quota.** A fast writer can overshoot the cap by what it writes in one check interval (15 s by default).

## Things found while building it

- **Codex's own sandbox (now opt-in) does not start inside Apptainer by default.** Apptainer marks the container root "unbindable" and leaves out `/dev/full`. Fixed in `incontainer/entry.sh` and the back end; after that it started every time (80 of 80 by hand, 40 of 40 in the suite). On the bare host the same sandbox failed at random in 27 of 72 sessions (cheap-judge experiment, November).
- **Blender's first CUDA render takes about 4.5 minutes in a fresh container** (kernel compilation, cached in the home folder). The runner copies a pre-built cache (`image/gpu-cache/`, 50 MB) into each trial. Rebuild it per GPU model and driver with `tests/warm_gpu_cache.sh`.
- **Codex with a ChatGPT login talks to `chatgpt.com`,** not `api.openai.com`. It also tries `*.oaiusercontent.com`, which is refused and not needed.
- **A trial folder nested too deep broke the proxy.** A unix socket path is limited to about 107 characters. The socket now lives under a short path (`$XDG_RUNTIME_DIR` or `/tmp`).
- **Two trials with the same name in different jobs killed each other** when one cleaned up. Container tags are now unique per trial folder.
- **Judges put their answer in a subfolder now and then.** One stray `result.json` in the judge's folder is accepted; none at all is pending.
- **Claude Code reads a prompt placed after `--allowedTools` as a tool name.** The prompt now follows `--`.
- **Codex's session files contain the ChatGPT account id** (not a token). Scrub them before publishing traces.
- **The proxy is not a bottleneck:** a 906 MB download ran at 36 MB/s through it, against 27 MB/s directly on the host a minute earlier.

## Token meter

API-key runs (`--auth api-key`) go through a host-side meter (`r2s/meter.py`), and the agent container holds no key:

- The CLI's base URL is `http://127.0.0.1:3129` inside the container. `incontainer/relay.py` pipes it to `net/sock/meter.sock`. The model hosts are taken off the egress allow-list, so the meter is the only route to the model.
- The meter forwards only the generation, token-count and model-list paths. It drops the client's auth headers and adds the real key, which lives only in the meter's environment, never in argv or the container. It also adds the workspace header from `ANTHROPIC_WORKSPACE_ID`.
- **Budget:** `limits.output_tokens` (task or `--cfg`) is one budget for the whole trial, subagents included. A request is admitted while (spent + reserved by requests in flight) < budget, so parallel calls overshoot by at most one reply. Then the meter answers 400 in the provider's format, and the attempt ends as `token_budget`, scored on what exists, like a timeout.
- **Usage it cannot read** is counted as `unread` and never guessed, and the trial is recorded as `pending`. A reply the agent abandons is still read to the end and counted. WebSocket upgrades and chunked request bodies are refused; Codex is configured for HTTP Responses without WebSockets.
- **Counters** are kept in `net/meter.json` after every request and reloaded on start, so `r2s resume` keeps the budget. The log is `net/meter.jsonl`, and the row carries `meter`.
- **Subscription runs** (Claude `setup-token`, ChatGPT login) are not metered. A third party may not intermediate Claude.ai credentials, so their row says `meter.mode = "self"` and token counts come from the agent's own report.

## Limits

- Token meter (`r2s/meter.py`): API-key runs only, tested against stub APIs; it has not metered a real provider yet. Subscription runs: token counts come from the agent's own report.
- One trial per command. Our lab server runs batches with `ops/recon_lane.sh` (repo root), one task after another.
- Real usage limits hit and handled: Claude Code's 5-hour limit (2026-12-01) and Antigravity's 5-hour quota (2026-12-11), both waited out and resumed in the same session. Weekly limits: Claude Code names the day ("resets Dec 15, 2am (America/Los_Angeles)"); the runner waits until then (one wait may last up to `max_limit_wait_s`, 8 days). An attempt that ends on a usage limit is a wait, not a working attempt: `max_attempts` (12) counts working attempts only, `max_limit_waits` (48) counts waits. Before 2026-12-13 the dated form fell back to 30 minutes and each retry used an attempt, so two Fable 5.2 runs ended at the cap. Codex's limit path is tested only with a scripted agent.
- Multi-hour runs work on Apptainer: dozens of batch runs since 2026-12-04, the longest 8.9 h.
- Judge accuracy is checked only on a simple scene with exact ground truth (`tests/tasks/smoke-table`, 8 of 8 for both judges), and for agreement between two judges on one real reconstruction. That is a plumbing test, not a study of judge quality.
- Docker back end: tested 2026-12-01/02 on a second machine (scripted suite, Codex 4 of 4, Claude Code 4 of 4 against the real service). See `ALIGNMENT.md`.

## Tests

| Command | What it checks | Model usage |
|---|---|---|
| `python tests/test_units.py` | Login handling, limit messages, allow-list, judge scoring, leak check, lock cache | None |
| `python tests/run_robustness.py` | 44 scripted tests: isolation, network, limits, resume, cheating outputs, soak, preinstalled packages | None |
| `R2S_BACKEND=apptainer python tests/test_deterministic_eval.py` | Deterministic measuring on a synthetic kitchen (13 invariant checks) | None |
| `python tests/run_agents.py --agent codex --model gpt-6-luna` | Real agent CLIs: single run, abort and resume, runner killed and resume, parallel trials | Cheap model |
| `python tests/replay_all.py <runs folder>` | Stored reconstructions give the same format report in the sandbox as on the host | None |

The latest results on each back end are in `ALIGNMENT.md` ("Test results on each back end"). The tasks these tests
use are in `tests/tasks/`; they are test fixtures, not evaluation tasks.

## Layout

```
r2s/              the runner: prepare, trial, agents (Codex, Claude Code, Antigravity), judge, meter, egress proxy,
                  back ends (Apptainer, Docker), in-container entry, relay and gateway
r2s/verifier/     shared scoring code (mounted read-only at /opt/r2s in the verifier) and the format-check verifier
image/            r2s-base.def (Apptainer), Dockerfile, requirements/ (the pinned packages), build.sh, gpu-cache/
tasks/            tasks made by `r2s prepare` (not kept in git)
tests/            the test suites, tests/tasks/ (test fixtures), probes/ (scripted agents), results*.json
tools/            gpu_hold.py (GPU markers) and weight_audit.py (the model-weight check the runner makes after every trial, by hand)
jobs/             trial folders (not kept in git; safe to delete)
ALIGNMENT.md      decisions shared by the Apptainer and Docker back ends, open differences, test results
```

## Building the image

- **Apptainer:** `image/build.sh` builds `image/r2s-base.sif` from `image/r2s-base.def` (about half an hour, 5.7 GB).
  Base image by digest, apt from a dated snapshot, Blender 4.5.3 checked by sha256, Python packages from the pinned
  lists in `image/requirements/`. Then build the GPU kernel cache with `tests/warm_gpu_cache.sh`.
- **Docker:** `docker build -t r2s-base:0.3.4 -f image/Dockerfile image/`, then `tests/warm_gpu_cache_docker.sh`.
- **Or pull the built image** (public, no login): `docker pull ghcr.io/perception-last-exam/r2s-base@sha256:8bec6354da95b2adc73cb304aa351bbc9242378e23cb9668e255f8398d1fe668`
  (tag `0.3.2`, 9 layers, 5.9 GB compressed). The recipe here is newer (0.3.4: pycolmap with CUDA, Pillow in Blender's Python, pip
  that works in virtual environments); 0.3.4 is not on the registry yet.

Not in the repository: the built image, `image/gpu-cache/`, `jobs/`, `tasks/`, videos, and the stored
reconstructions for the replay test.
