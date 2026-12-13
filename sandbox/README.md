# r2s eval sandbox

A small evaluation sandbox for agent CLIs (Codex, Claude Code) that runs on Apptainer, without Harbor.
Both the solver and the evaluation can run on subscription logins (ChatGPT plan, Claude plan); no API key is needed.
Python standard library only. Written 2026-12-01 as a test build; the design follows BenchCAD 2.1's agent track.

## What one trial does

```
python -m r2s run --task tasks/smoke-table --agent codex --model gpt-6-luna --effort low
python -m r2s run --task tasks/smoke-table --agent claude-code --model claude-haiku-5-5 --effort low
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

## Evaluation: two ways

**Script verifier** (step 5 above). Plain code in a no-network container. No model, fully repeatable. Use it for anything code can measure.

**Agent judge.** For measurements that need a model to find the right object. It runs on a subscription login like the solver:

```
python -m r2s judge <trial folder> --agent codex --model gpt-6-luna --effort medium --parallel 4
python -m r2s judge <trial folder> --agent claude-code --model claude-haiku-5-5 --effort medium --parallel 4
```

- One judge run answers one question, in its own container.
- It sees the submission read-only at `/work/submission` and the question. It never sees the expected value, the other questions or the solver's working files.
- Its only network access is its own model host.
- It writes `result.json` with a value and a unit. The comparison with the private expected values happens afterwards, in plain code outside any container.
- Questions live in a private file named in `task.json` (`judge.queries`): `id`, `group`, `what_to_measure`, `expected`, `unit`, `error_bound` (`"5%"`, `"10%"`, `"exact"` or `"abs:X"`).
- Scores are reported at three levels: single measurements, groups (every measurement of a group correct), and the whole scene.
- "Object missing from the reconstruction" counts as wrong. A judge that crashes or leaves no answer is **pending**, to be judged again; it never counts against the reconstruction.
- Results go to `<trial>/judge/<agent>-<model>/scores.json`, so several judges can score the same trial side by side.

The judge prompt is the round-2 `judge.md`, copied into the task folder.

## Result states

- `scored`: the verifier gave a score from 0 to 1.
- `no_submission`: the agent left nothing to score. Counts as 0.
- `pending`: no valid score. The verifier failed, or the agent ended on an error it did not get past. The numbers are kept under `provisional` but do not count. A pending trial must be run again; it is never dropped silently.

A trial stopped by the time or disk limit is scored on what exists at that point.

## Subscription logins

| Agent | How the login gets in | Notes |
|---|---|---|
| Codex, ChatGPT plan | A copy of `~/.codex/auth.json` goes into the trial's `CODEX_HOME` and is removed when the trial ends. | Refused if the login is older than 7.5 days: Codex refreshes at about 8 days, and a refresh inside the container would leave the host copy stale. Run any `codex` command on the host first. If a refresh happens anyway, the new login is copied back to the host with a backup. |
| Claude Code, Claude plan | A token from `claude setup-token`, read from `CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_OAUTH_TOKEN` or `CLAUDE_OAuth_token` in the environment, or from `~/.config/r2s/claude_oauth_token` (mode 600). | The token is passed in the container's environment and written nowhere. The host login file (`~/.claude/.credentials.json`) is never read. |
| Antigravity (Gemini), Google login | A copy of `~/.gemini/antigravity-cli/antigravity-oauth-token` in the trial home, removed when the trial ends. Its own proxy reaches the host allow-list proxy through `incontainer/gateway.py` (`R2S_GATEWAY=1`). | Apptainer only so far. |


API keys also work (`--auth api-key`; `CODEX_API_KEY`/`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `ANTHROPIC_WORKSPACE_ID` for organisation keys). With an output-token budget (`limits.output_tokens`) the run is metered: the key stays on the host and the meter adds it (see "Token meter").

Both CLIs keep their own permission system on: Codex in workspace-write mode with its bubblewrap sandbox, Claude Code in auto mode. Nothing is bypassed.

What each agent's own commands can see of its login, checked inside the sandbox:

- **Claude Code** does not pass the subscription token to the commands it runs. (An API key is passed on, so prefer the token.)
- **Codex** needs its login as a file, and its commands can read that file.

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

## Test results (2026-12-01, this server)

**No model usage:**

- `python tests/test_units.py`: **14 of 14**. Login handling with dummy files (too-old login refused, copy in and removal, refreshed login handed back, conflict kept), limit messages, the allow-list, judge scoring, the leak check.
- `python tests/run_robustness.py`: **33 of 33**, in about 4.8 minutes. List below.
- `python tests/replay_all.py ../round2-runs`: **20 of 20** stored reconstructions (10 videos, Blender and OpenUSD) give the same checker report in the sandbox verifier as on the host.

**Real agents on subscription logins, cheap models:**

- Codex 0.169.0 with the ChatGPT login, `gpt-6-luna` at low effort (`python tests/run_agents.py --agent codex --model gpt-6-luna`): **4 of 4**. Single run, abort then resume in the same session, runner killed then resume, three trials in parallel.
- Claude Code 2.1.332 with a `claude setup-token` token, `claude-haiku-5-5` at low effort (`python tests/run_agents.py --agent claude-code --model claude-haiku-5-5`): **4 of 4**, same tests. Auto permission mode, no permission denials.
- The first Codex run of the Blender smoke task scored 11 of 13: the verifier caught two real errors (objects sunk 4 cm into the table). All later runs by both agents scored 13 of 13.
- No credential left in any trial folder, no exact credential value in any kept file, and the host logins were not changed.

**Judges on subscription logins** (`python -m r2s judge`), both at once on the same trial:

- Reference solution of the smoke task, 8 questions with exact ground truth: Codex `gpt-6-luna` medium **8 of 8** (34 to 54 s per question); Claude Code `claude-haiku-5-5` medium **8 of 8** (21 to 32 s per question).
- A real kitchen reconstruction (IMG_1998, Astra, Blender, 60 MB), three real measurement phrases, no ground truth yet. The two judges agree: chopsticks 6 and 6; ladle length 259.6 and 260.1 mm; rack height 103.28 and 103.28 mm.

**Real video task** (`tasks/real-IMG_6990`, the round-2 solver prompt):

- Codex, `gpt-6-luna` at medium effort: finished by itself in 12 minutes. 15 commands, 17,109 output tokens, 124 entities, a 527-frame render matching the input. The output checker reports no errors. The only hosts contacted were `chatgpt.com` and `ab.chatgpt.com`.
- Claude Code, `claude-haiku-5-5` at medium effort, on the subscription token: **hit a real usage limit** after 6.4 minutes ("You've hit your 5-hour limit · resets 5:20am"). The runner read the reset time, waited 1 h 56 min, and resumed the same session, which finished the task in another 10.2 minutes. 0 permission denials, no credential left behind. The output checker reports 2 errors in Haiku's output, so the score is 0.0; that is about the model's work, not the sandbox.
- These check the plumbing on a real prompt and video. They say nothing about reconstruction quality.

**The 33 scripted tests:**

**Docker** (second machine, 2026-12-02): Scripted agents, no model usage (`python tests/run_robustness.py`): **25 of 25 pass**, in about 2.2 minutes. Details in `tests/results.json`. (Apptainer, 2026-12-01. The suite has 32 tests since 2026-12-02; on Docker all 32 pass, see `tests/results-docker.json`.)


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
- runner killed during the verifier step, then resume
- more trials than free GPUs: wait, never share
- soak: 200 trials, 8 at a time
- 900 MB package download through the proxy
- trial folder path longer than a socket path allows
- reference solution scores 13 of 13; scripted judge: right, wrong, missing, pending
- a credential printed by the agent is flagged with the file name
- same trial name in two jobs at once: neither kills the other
- no helper processes left behind

## Things found while building it

- **Codex's own sandbox does not start inside Apptainer by default.** Apptainer marks the container root "unbindable" and leaves out `/dev/full`. Fixed in `incontainer/entry.sh` and the back end; after that it started every time (80 of 80 by hand, 40 of 40 in the suite). On the bare host the same sandbox failed at random in 27 of 72 sessions (cheap-judge experiment, November).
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
- One trial per command. For batches on the Apptainer server, `tools/recon_lane.sh` runs videos one after another (per-video lock, continues stopped runs).
- Real usage limits hit and handled: Claude Code's 5-hour limit (2026-12-01) and Antigravity's 5-hour quota (2026-12-11), both waited out and resumed in the same session. Weekly limits: Claude Code names the day ("resets Dec 15, 2am (America/Los_Angeles)"); the runner waits until then (one wait may last up to `max_limit_wait_s`, 8 days). An attempt that ends on a usage limit is a wait, not a working attempt: `max_attempts` (12) counts working attempts only, `max_limit_waits` (48) counts waits. Before 2026-12-13 the dated form fell back to 30 minutes and each retry used an attempt, so two Fable 5.2 runs ended at the cap. Codex's limit path is tested only with a scripted agent.
- Multi-hour runs work on Apptainer: 32 batch runs since 2026-12-04, the longest 8.9 h (Fable 5.2), Gemini 4 Carbon up to 2.6 h.
- Judge accuracy is checked only on a simple scene with exact ground truth, and for agreement between two judges on one real scene. That is a plumbing test, not a study of judge quality.
- Docker back end: tested 2026-12-01/02 on a second machine (scripted suite, Codex 4 of 4, Claude Code 4 of 4 against the real service). See `DOCKER_HANDOFF.md` and `ALIGNMENT.md`.

## Layout

```
r2s/            runner: backends, trial, agents (Codex, Claude Code, Antigravity), judge, meter, egress proxy, in-container entry, relay and gateway
r2s/verifier/   shared scoring library, mounted read-only at /opt/r2s in the verifier container
image/          r2s-base.def (Apptainer), Dockerfile, seccomp-nested-sandbox.json and apparmor-r2s-nested (Docker), build.sh, gpu-cache/
tasks/          smoke-table (with judge questions), det-kitchen, real-IMG_6990, hello, _probe, agy-preflight, recon-<video>-<variant>
tests/          test_units.py, test_deterministic_eval.py, run_robustness.py, run_agents.py, replay_all.py, probes/, replay/, results*.json
tools/          batch lanes, status, GPU marker, disk guard, archive (Apptainer server)
jobs/           trial folders (safe to delete)
```

Build the image: `image/build.sh` (about 7 minutes; 960 MB). It copies an unpacked Blender 4.5.3 from the host path named in the `%files` line of `image/r2s-base.def`; change that line on another machine. Then build the GPU kernel cache with `tests/warm_gpu_cache.sh`.

Not in the repository: the built image, `image/gpu-cache/`, `jobs/`, the video for `tasks/real-IMG_6990` (put the normalized `IMG_6990.mp4` at `tasks/real-IMG_6990/input/input.mp4`; `input.sha256` checks it), and the stored reconstruction for the replay test (`tests/replay/IMG_6990/output/`).
