# r2s eval sandbox

A small evaluation sandbox for agent CLIs (Codex, Claude Code) that runs on Apptainer, without Harbor.
Python standard library only. Written 2026-12-01 as a test build; the design follows BenchCAD 2.1's agent track.

## What one trial does

```
python -m r2s run --task tasks/smoke-table --agent codex --model gpt-6-luna --effort low
```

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

## Result states

- `scored`: the verifier gave a score from 0 to 1.
- `no_submission`: the agent left nothing to score. Counts as 0.
- `pending`: no valid score. The verifier failed, or the agent ended on an error it did not get past. The numbers are kept under `provisional` but do not count. A pending trial must be run again; it is never dropped silently.

A trial stopped by the time or disk limit is scored on what exists at that point.

## What is taken from BenchCAD 2.1

- The agent sees `/task` read-only and works in `/work`.
- Network goes through one gate outside the container, and everything else is unreachable.
- The verifier is a separate container with no network. It never runs what the agent wrote, and it copies the output in without following links.
- No-submission is 0; infrastructure failures are pending, not 0.
- Every row carries digests: image, sandbox code, task, verifier.
- The tests include outputs that try to get a score without doing the task.

Also taken (2026-12-02): the metering proxy that enforces one output-token budget at the model API, for API-key runs. See "Token meter".

## Agents and logins

| Agent | Login | How it gets in |
|---|---|---|
| Codex | ChatGPT plan | A copy of `~/.codex/auth.json` in the trial's `CODEX_HOME`, removed when the trial ends. Refused if the login is older than 7.5 days, because Codex would refresh it inside the container. |
| Codex | API key | `CODEX_API_KEY` from a host variable (`--auth api-key`). |
| Claude Code | Subscription | A token from `claude setup-token`, in `~/.config/r2s/claude_oauth_token` (mode 600) or `CLAUDE_CODE_OAUTH_TOKEN`. The host login file is never read. |
| Claude Code | API key | `ANTHROPIC_API_KEY` from a host variable; `workspace_id` in `--agent-cfg` for organisation keys. |

Both CLIs keep their own permission system on: Codex in workspace-write mode with its bubblewrap sandbox, Claude Code in auto mode. Nothing is bypassed.

## What is enforced, and what is not

Enforced (each has a test):

- Host files are not visible. The image, `/task` and the runner's scripts are read-only.
- No direct internet, no DNS, no access to host ports. Only allow-listed HTTPS hosts through the proxy; IP addresses, other ports, look-alike domains and plain HTTP are refused. Refusals are logged.
- Memory, CPU and process limits (kernel cgroups). Time and disk limits (runner watchdog).
- Everything in the container dies when it stops, detached processes included.
- The agent cannot reach the ground truth, the verifier, other trials, or the request log.

Not enforced:

- **GPU choice (Apptainer).** `CUDA_VISIBLE_DEVICES` is set, and Blender then sees one GPU. A process that clears the variable can use the others. The Docker back end enforces it with `--gpus device=N`.
- **The agent can read its own login token.** A subscription CLI has to hold it. With the `installs` network profile some public hosts are reachable. For leaderboard runs, prefer the `model` profile or API keys.
- **Folder names leak.** `/proc/self/mountinfo` shows the host path of `/task`. The files next to it are not reachable. Keep ground truth outside the task folder if the name matters.
- **Disk is a watchdog, not a quota.** A fast writer can overshoot the cap by what it writes in one check interval (15 s by default).

## Test results (2026-12-01, this server)

Scripted agents, no model usage (`python tests/run_robustness.py`): **25 of 25 pass**, in about 2.2 minutes. Details in `tests/results.json`. (Apptainer, 2026-12-01. The suite has 32 tests since 2026-12-02; on Docker all 32 pass, see `tests/results-docker.json`.)

- ok agent scores 1
- no-op agent scores 0
- isolation, network and GPU
- time limit stops everything and keeps partial output
- detached process dies with the container
- disk limit
- memory limit
- process limit
- usage limit: wait and resume
- cheating outputs
- abort, then resume
- runner crash, then resume
- second runner on the same trial is refused
- four trials in parallel, one GPU each
- verifier is repeatable
- broken verifiers give pending
- tampered task input is refused
- token-like strings in logs are flagged
- agent error gives pending, not a score
- usage limit, Claude Code message form
- egress proxy killed mid-run is restarted
- Claude Code binary against a stub model API
- Claude Code: abort, then resume the same session (stub API)
- Codex's own sandbox starts inside the container, 40 of 40
- no helper processes left behind

Real agent, Codex 0.169.0 with a ChatGPT login, `gpt-6-luna` at low effort (`python tests/run_agents.py --agent codex --model gpt-6-luna`):

- Blender smoke task: 56 s, scored 11 of 13. The verifier caught two real errors (objects sunk 4 cm into the table). Later runs of the same task scored 13 of 13.
- Abort mid-run, then resume: same session, scored.
- Kill the runner mid-run, then resume: container cleaned up, same session, scored.
- Three trials in parallel on three GPUs: all scored.
- No credentials left in any trial folder; no token-like strings in logs; the host login was not changed.

Real video task (`tasks/real-IMG_6990`, the round-2 solver prompt, `gpt-6-luna` at medium effort): finished by itself in 12 minutes. 15 commands, 17,109 output tokens, 124 entities, a 527-frame render matching the input. The output checker in the verifier reports no errors. The only hosts contacted were `chatgpt.com` and `ab.chatgpt.com`. This checks the plumbing on a real prompt and video; it says nothing about reconstruction quality.

Replay: an existing Astra reconstruction of the same video, copied in by a scripted agent, gives the same checker report in the sandbox verifier as the original host check (791 entities, 527 frames, no errors).

Claude Code 2.1.332:

- Tested with the real binary against a stub model API inside the container: tool call runs, output is scored, abort and resume keep the session. These two tests allow the Bash tool by rule, because auto mode needs the real service.
- **Not tested against the real service.** The only API key on this machine is an organisation key that needs a workspace id, and there is no `claude setup-token` token yet. Once one exists: `python tests/run_agents.py --agent claude-code --model claude-haiku-5-5`.

## Things found while building it

- **Codex's own sandbox does not start inside Apptainer by default.** Apptainer marks the container root "unbindable" and leaves out `/dev/full`. Fixed in `incontainer/entry.sh` and the back end; after that it started 80 times out of 80. On the bare host the same sandbox failed at random in 27 of 72 sessions (cheap-judge experiment, November).
- **Blender's first CUDA render takes about 4.5 minutes in a fresh container** (kernel compilation, cached in the home folder). The runner copies a pre-built cache (`image/gpu-cache/`, 50 MB) into each trial. Rebuild it per GPU model and driver with `tests/warm_gpu_cache.sh`.
- **Codex with a ChatGPT login talks to `chatgpt.com`,** not `api.openai.com`. It also tries `*.oaiusercontent.com`, which is refused and not needed.

## Token meter

API-key runs (`--auth api-key`) go through a host-side meter (`r2s/meter.py`), and the agent container holds no key:

- The CLI's base URL is `http://127.0.0.1:3129` inside the container. `incontainer/relay.py` pipes it to `net/sock/meter.sock`. The model hosts are taken off the egress allow-list, so the meter is the only route to the model.
- The meter forwards only the generation, token-count and model-list paths. It drops the client's auth headers and adds the real key, which lives only in the meter's environment, never in argv or the container. It also adds the workspace header from `ANTHROPIC_WORKSPACE_ID`.
- **Budget:** `limits.output_tokens` (task or `--cfg`) is one budget for the whole trial, subagents included. A request is admitted while (spent + reserved by requests in flight) < budget, so parallel calls overshoot by at most one reply. Then the meter answers 400 in the provider's format, and the attempt ends as `token_budget`, scored on what exists, like a timeout.
- **Usage it cannot read** is counted as `unread` and never guessed, and the trial is recorded as `pending`. A reply the agent abandons is still read to the end and counted. WebSocket upgrades and chunked request bodies are refused; Codex is configured for HTTP Responses without WebSockets.
- **Counters** are kept in `net/meter.json` after every request and reloaded on start, so `r2s resume` keeps the budget. The log is `net/meter.jsonl`, and the row carries `meter`.
- **Subscription runs** (Claude `setup-token`, ChatGPT login) are not metered. A third party may not intermediate Claude.ai credentials, so their row says `meter.mode = "self"` and token counts come from the agent's own report.

## Limits

- Subscription runs are self-metered (see "Token meter"). The meter is tested against stub APIs only: no API key was available, so it has not metered a real provider yet.
- One trial per command. No job runner for many tasks × agents × repeats yet.
- A real usage limit has not been hit in the sandbox. The wait-and-resume path is tested with scripted agents that print Codex's and Claude Code's limit messages.
- The longest real run so far is under an hour. Multi-hour runs are untested.
- Docker back end: tested 2026-12-01 on a second machine (25 of 25 scripted, Codex 4 of 4). Claude Code 4 of 4 against the real service on Docker; not yet on Apptainer. See `DOCKER_HANDOFF.md`.

## Layout

```
r2s/            runner (backends, trial, agents, egress proxy, in-container entry and relay)
image/          r2s-base.def (Apptainer), Dockerfile, seccomp-nested-sandbox.json and apparmor-r2s-nested (Docker), build.sh, gpu-cache/
tasks/          smoke-table, real-IMG_6990, hello, _probe
tests/          run_robustness.py, run_agents.py, probes/, replay/, results*.json
jobs/           trial folders (safe to delete)
```

Build the image: `image/build.sh` (about 7 minutes; 960 MB). It copies an unpacked Blender 4.5.3 from the host path named in the `%files` line of `image/r2s-base.def`; change that line on another machine. Then build the GPU kernel cache with `tests/warm_gpu_cache.sh`.

Not in the repository: the built image, `image/gpu-cache/`, `jobs/`, the video for `tasks/real-IMG_6990` (put the normalized `IMG_6990.mp4` at `tasks/real-IMG_6990/input/input.mp4`; `input.sha256` checks it), and the stored reconstruction for the replay test (`tests/replay/IMG_6990/output/`).
