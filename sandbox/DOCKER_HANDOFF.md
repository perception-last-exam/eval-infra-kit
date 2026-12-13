# Docker back end: hand-off

## Changes 2026-12-02 (same machine)

Scripted suite on Docker: **32 of 32** (`tests/results-docker.json`). New tests are marked "new".

- **Provider-side web search off in both CLIs** (new test `t_no_provider_web_search`). Claude Code already had `--disallowedTools WebSearch WebFetch`. The Codex config now sets `web_search = "disabled"`; Codex 0.172 accepts `disabled | cached | indexed | live`. That search runs through an allowed model host, so the egress log never sees it.
- **Codex background traffic removed:** `check_for_update_on_startup = false`, plus `[features] plugins = false, remote_plugin = false`. Without these, Codex 0.172 fetches about 14 KB from `github.com` on every start. `ab.chatgpt.com` (feature flags) is still attempted, and the proxy refuses it.
- **Token meter** (`r2s/meter.py`, README "Token meter"): API-key runs only, with no key in the container. New tests:
  - `t_meter_unit`: 12 checks on the host against a stub;
  - `t_meter_claude` and `t_meter_budget`: the real Claude Code binary;
  - `t_codex_stub`, `t_codex_stub_budget` and `t_codex_stub_resume`: the real Codex binary against `tests/probes/stub_openai.py`, with its own bubblewrap sandbox on. The meter's count matches Codex's own report (60 = 60).
- **Codex 0.172 "code mode":** its tools come in an `additional_tools` input item, and the shell is reached through a custom `exec` tool whose input is JavaScript calling `tools.exec_command({cmd})`. `stub_openai.py` answers in that form.
- **Image pinning** (`image/Dockerfile`, built as `r2s-base:0.2`, now the default; 32/32 on it). The 2026-12-01 results above were on the unpinned `r2s-base:0.1`.
  - base `ubuntu:24.04@sha256:562111b8…`, the digest the tested image was built from;
  - Blender checked against its published sha256;
  - apt from the dated snapshot `20261201T000000Z`. The snapshot server is HTTPS-only, so `ca-certificates` comes from the normal archive first. The snapshot server is slow (about 11 s per index), and builds take much longer.
- **Test results per back end:** `run_robustness.py` writes `results.json` (Apptainer) or `results-<backend>.json`, and `run_agents.py` writes `results-agents-<agent>[-<backend>].json`. A run no longer overwrites the other back end's committed results.
- The egress proxy already refused names that resolve to non-public addresses. The 2026-12-01 research notes that list this as missing are wrong.

## Result (2026-12-01, second machine)

Machine: Ubuntu 22.04, kernel 5.15, Docker 25.0.3 (rootful, NVIDIA runtime), 8 RTX A6000 (driver 545.23.08), shared with other users' jobs.

- **Scripted suite: 25 of 25** with `R2S_BACKEND=docker` (`tests/results-docker.json`).
- **Codex 0.172.0, ChatGPT login, `gpt-6-luna` low: 4 of 4** (single, abort/resume, runner crash/resume, three in parallel; `tests/results-agents-codex-docker.json`). Scores 0.85 to 1.0, about 60 s each. Codex's own bubblewrap sandbox stayed on. Hosts used: `chatgpt.com`, `ab.chatgpt.com`, `pypi.org`, `files.pythonhosted.org`; refused: `*.oaiusercontent.com` (as on Apptainer). Host login unchanged, no credentials left in trial folders.
- **Claude Code 2.1.333 against the real service, `setup-token` login, `claude-haiku-5-5` low: 4 of 4** (same four tests; `tests/results-agents-claude-code-docker.json`). All scored 1.0 in 30 to 50 s. Hosts used: `api.anthropic.com`, `pypi.org`, `files.pythonhosted.org`; nothing refused. This is the first real-service run of Claude Code on either back end.
  - The secret scan flagged one string per trial: `state/claude/policy-limits.json.signature.json`, a server-signed policy cache (JWS type `cc-signed-cache+jws`: plan and limits, not a credential). `count_secrets` now skips exactly that type.
  - For API-key runs with an organisation key, `agents.py` now also reads the workspace id from `ANTHROPIC_WORKSPACE_ID`.

What changed to get there:

1. **Point 1, Codex's sandbox: option (a).** Docker's default seccomp profile blocks `unshare` (bwrap: "No permissions to create a new namespace"), and AppArmor `docker-default` blocks the mount calls. Containers whose agent has its own sandbox (`ContainerSpec.nested_sandbox`) now get `image/seccomp-nested-sandbox.json` (moby v25.0.3 default plus `unshare`, `clone`, `clone3`, `setns`, `mount`, `umount2`, `pivot_root` and the new mount API) and AppArmor `unconfined`. `--cap-drop ALL` and `no-new-privileges` stay. 40 of 40 starts.
   - Tighter AppArmor: `image/apparmor-r2s-nested` is docker-default plus `mount`/`pivot_root`. Loading it needs root, so it is **not loaded or tested**: `sudo apparmor_parser -r -W image/apparmor-r2s-nested`, then `export R2S_APPARMOR_NESTED=r2s-nested` and rerun `t_codex_inner_sandbox t_isolation`.
2. **Point 3, runner crash:** `pids_with_tag` does see the container's processes here (rootful daemon, but `--user` keeps the host uid). `Trial.run(resume=True)` now also calls `backend.reap()`, which removes the container by name.
3. **Point 5, GPU:** with `--gpus device=N` the container sees one GPU as index 0, so `CUDA_VISIBLE_DEVICES` is left unset (the host index would break CUDA). Both back ends now export `R2S_GPU=<host index>`; the isolation and parallel tests check it, and on Docker that `nvidia-smi` lists exactly one GPU. OptiX works with the `graphics` capability.
4. **Point 6, GPU cache:** `tests/warm_gpu_cache_docker.sh`. On the A6000 (sm_86) Blender ships prebuilt kernels, so the warm-up takes 15 s and the cache is 1 MB (OptiX only).
5. **Points 4, 7, 9:** files in trial folders belong to the host user; `/dev/shm` over `--read-only` works; the limits probe passes. Point 2: env files are gone after start.
6. **Not Docker-specific, found here:**
   - The egress socket path exceeded the 108-byte unix socket limit on a deeper checkout (`OSError: AF_UNIX path too long`). `egress.py` now binds by file name from inside the folder.
   - `t_usage_limit_claude` assumed a UTC host; it now compares in local time.
   - `pick_gpu` skipped every GPU with over 2 GB in use, which never happens on a shared machine. `R2S_GPU_MAX_USED_MB` raises that (the runs above used 44000).

**Open for Bryan:** `docker inspect` shows a container's environment to every member of the `docker` group (23 users on this machine). The env file only keeps secrets out of `ps`. Docker group membership is root-equivalent anyway, so on a shared Docker host, treat API keys passed to trials as visible to those users.

---

For the agent finishing this on a machine that has Docker. Read `README.md` first for what the sandbox does.

## Get the code

```bash
git clone git@github.com:perception-last-exam/eval-infra-kit.git
cd eval-infra-kit && git checkout eval-sandbox && cd sandbox
```

Everything is in `sandbox/` on the branch `eval-sandbox`. Python 3.10 or newer, standard library only. Commit your Docker work to this branch.

Not in the repository, by design:

- **The image.** Build it: `docker build -t r2s-base:0.2 -f image/Dockerfile image/`.
- **The GPU kernel cache** (`image/gpu-cache/`). Machine-specific; build it on your machine (point 6 below).
- **The video for `tasks/real-IMG_6990`.** Put the normalized `IMG_6990.mp4` at `tasks/real-IMG_6990/input/input.mp4`; `input.sha256` checks it. Not needed for the test suite.
- **The stored reconstruction for the replay check** (`tests/replay/IMG_6990/output/`). Any finished reconstruction of that video works. Not needed for the test suite.
- **Credentials.** Never commit any. Codex uses the machine's `~/.codex/auth.json` or an API key variable; Claude Code uses a `claude setup-token` token or an API key variable.

## Rules that come with the project

- Do not run an agent with its own sandbox or permission system bypassed unless Bryan says so. This matters for point 1 below.
- Use cheap models at low effort for tests (`gpt-6-luna`, `claude-haiku-5-5`). The scripted suite costs nothing.
- A test that cannot run is a failed test. Report what you could not test.

## State

- **Apptainer back end: built and tested** on a server with Apptainer 1.5.4, no Docker, 8 H100s. See `README.md`, "Test results":
  - 33 scripted robustness tests and 14 unit tests, no model usage;
  - Codex with a ChatGPT login and Claude Code with a Claude plan token, each through single run, abort/resume, runner-crash/resume and three trials in parallel;
  - both as judges (`python -m r2s judge`) on subscription logins;
  - 20 stored reconstructions replayed through the verifier, same report as on the host.
- **Docker back end: a skeleton, never run.** The machine it was written on has no Docker.
  - `r2s/backends.py`, class `DockerBackend`: builds the `docker run` command, passes secrets through an env file, stops and removes the container by name.
  - `image/Dockerfile`: same content as `image/r2s-base.def`.
- Everything else is shared and does not know which back end runs: `r2s/trial.py`, `r2s/agents.py`, `r2s/egress.py`, `r2s/incontainer/`, the tasks and the tests.

Select the back end with `--backend docker` or `R2S_BACKEND=docker`. The image defaults to `r2s-base:0.2`, or `R2S_IMAGE`.

## Goal

The same tests pass on Docker as on Apptainer:

```bash
docker build -t r2s-base:0.2 -f image/Dockerfile image/
python tests/test_units.py                                            # unit tests, back end independent
R2S_BACKEND=docker python tests/run_robustness.py                     # scripted tests, no model usage
R2S_BACKEND=docker python tests/run_agents.py --agent codex --model gpt-6-luna
R2S_BACKEND=docker python tests/run_agents.py --agent claude-code --model claude-haiku-5-5
R2S_BACKEND=docker python -m r2s judge <a finished trial> --agent codex --model gpt-6-luna
```

`tests/run_robustness.py` and `tests/run_agents.py` call `python -m r2s run` without `--backend`, so the environment variable is enough.

## What the contract is

A back end gets a `ContainerSpec` and must give these guarantees. The tests check each one.

1. **Files.** Only the listed mounts are visible. The image is read-only. `/work`, `/tmp`, `/home/agent`, `/opt/state` and `/dev/shm` are writable and private to the trial. `/task` is read-only.
2. **Network.** The container has no network of its own (`--network none`). Its only way out is the unix socket mounted at `/run/r2s/egress.sock`; `incontainer/relay.py` listens on `127.0.0.1:3128` inside and pipes to it. The host-side proxy (`r2s/egress.py`) enforces the allow-list and logs every request. Nothing in this path is Apptainer-specific. The socket's host folder is short on purpose (`$XDG_RUNTIME_DIR/r2s-<uid>/<hash>/`, or under `/tmp`): a unix socket path is limited to about 107 characters. The Docker daemon must be able to bind-mount that folder; with rootless Docker or user-namespace remapping, check it.
3. **Environment.** Only the variables in `spec.env` reach the container. Nothing from the host environment. Secrets never appear on a command line.
4. **Limits.** `memory_mb`, `cpus`, `pids` are enforced by the kernel. Time and disk are enforced by the runner's watchdog.
5. **Stop.** `stop()` kills every process of the container, including detached ones. `reap()` cleans up after a runner that died. The container name is `<trial name>-<hash of the trial folder>`, so two jobs can use the same trial names; never clean up by trial name alone.
6. **GPU.** With `spec.gpu = "3"` the container can use GPU 3.

## Known differences to check, in order of risk

1. **Codex's own sandbox (bubblewrap) inside Docker. This is the main open point.**
   - Codex runs each shell command under bubblewrap, which needs unprivileged user namespaces inside the container. Docker's default seccomp and AppArmor profiles usually block that.
   - Test without model usage: `python tests/run_robustness.py t_codex_inner_sandbox`. It starts Codex's sandbox 40 times inside the container and checks what it lets a command write. On Apptainer it is 40 of 40 after two fixes (see "Apptainer-specific fixes").
   - If it fails, the options are: (a) a custom seccomp profile that allows `unshare`, `mount`, `pivot_root` and `clone` with new namespaces, plus an AppArmor profile that allows user namespaces (on Ubuntu 24.04 hosts also check `kernel.apparmor_restrict_unprivileged_userns`); or (b) turn Codex's own sandbox off and rely on the container.
   - **(b) needs Bryan's explicit OK.** His standing rule is: never run an agent with its sandbox or permissions bypassed. Harbor and BenchCAD do (b). Do not choose it silently.
   - Codex 0.169's Landlock mode is not an alternative: it refuses filesystem-restricted runs without bubblewrap.
2. **The env file.** `DockerBackend.start()` writes `<trial>/.runner/<name>.env` with mode 600, starts the container, waits until it is running, and deletes the file. Check the file is gone after start, and that `docker inspect` output is not readable by other users of the machine (it shows the environment).
3. **Runner crash.** Killing the `docker run` client does not stop the container; the daemon keeps it. `reap()` removes it by name. The test "runner crash, then resume" covers this. Its assertion `container_processes_after_crash > 0` uses `pids_with_tag` (a scan of `/proc/*/environ` for `R2S_TRIAL=<name>`); with a rootful daemon those processes may not be readable. Replace that check with `docker ps --filter name=` for the Docker case.
4. **File ownership.** The command uses `--user uid:gid` so files in the trial folder belong to the host user. With rootless Docker or user-namespace remapping this changes; the collector and the cleanup must still be able to read and delete everything.
5. **GPU.** `--gpus device=N` hides the other GPUs, which is stronger than Apptainer (there `CUDA_VISIBLE_DEVICES` is only a request). Needs the NVIDIA Container Toolkit. OptiX needs the `graphics` driver capability; the Dockerfile sets `NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics`. The isolation test renders with Blender on the GPU and fails if no GPU device is used.
6. **GPU kernel cache.** Blender compiles its CUDA kernels on first use: about 4.5 minutes on an H100, then cached in `~/.nv/ComputeCache`. A fresh home per trial would pay that every time. The runner copies `image/gpu-cache/` into each trial's home. That cache is specific to the GPU model and driver, so rebuild it on the Docker machine (`tests/warm_gpu_cache.sh` is the Apptainer version; do the same two renders in a Docker container).
7. **`/dev/shm`.** The spec mounts the trial's `tmp/shm` over `/dev/shm`. Check Docker accepts that together with `--read-only`.
8. **`--cap-drop ALL` and `--security-opt no-new-privileges`.** Both are in the command. If point 1 needs namespaces, these may have to change; keep them as tight as that allows.
9. **Limits probe.** `Trial._limits_ok()` starts a tiny container with limits to see if the host can enforce them. It should simply pass on Docker.

## Apptainer-specific fixes that Docker should not need

- `R2S_PRIVATE_MOUNTS=1`: Apptainer marks the container root "unbindable", which makes bubblewrap fail with `Can't bind mount /oldroot/ on /newroot/`. `incontainer/entry.sh` then re-enters through `unshare --user --mount --propagation private`. Set only when `backend.root_unbindable` is true.
- `--bind /dev/full:/dev/full`: `--containall` leaves `/dev/full` out and bubblewrap needs it.
- Variables go through `APPTAINERENV_*` in the launcher's environment.

## Not built yet (either back end)

- ~~A token meter~~ and ~~stub-API tests for Codex~~: built 2026-12-02. See README "Token meter", `r2s/meter.py`, `tests/probes/stub_openai.py`.
- **Claude Code with a subscription** needs a token from `claude setup-token` in `~/.config/r2s/claude_oauth_token` (mode 600) or `CLAUDE_CODE_OAUTH_TOKEN`. The host login file is deliberately never read.
- **A job command** that runs many tasks × agents × repeats with a concurrency limit. Today each `python -m r2s run` is one trial; run several at once for parallelism.
- **Plain HTTP through the proxy.** Refused today; everything agents needed so far is HTTPS.
- **Multi-hour runs.** The longest real run is 17 minutes of agent time. One real usage limit has been hit and handled on Apptainer (Claude Code, 5-hour limit: 1 h 56 min wait, same session resumed); Codex's limit path is tested only with a scripted agent.

## Files

```
r2s/backends.py      back ends (Apptainer tested, Docker skeleton)
r2s/trial.py         one trial: stage, agent attempts, watchdog, collect, verify, result row
r2s/agents.py        Codex, Claude Code, scripted fake; usage-limit parsing; credential-leak check
r2s/judge.py         agent judge: one question per container, scored against private values afterwards
r2s/egress.py        host-side allow-list proxy
r2s/incontainer/     entry.sh and relay.py, mounted read-only at /opt/r2s
image/               r2s-base.def, Dockerfile, build.sh, gpu-cache/
tasks/               smoke-table (Blender task with private ground truth), real-IMG_6990, hello, _probe
tests/               test_units.py, run_robustness.py, run_agents.py, replay_all.py, probes/, replay/
```
