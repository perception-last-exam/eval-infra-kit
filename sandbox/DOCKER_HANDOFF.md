# Docker back end: hand-off

For the agent finishing this on a machine that has Docker. Read `README.md` first for what the sandbox does.

## Get the code

```bash
git clone git@github.com:perception-last-exam/eval-infra-kit.git
cd eval-infra-kit && git checkout eval-sandbox && cd sandbox
```

Everything is in `sandbox/` on the branch `eval-sandbox`. Python 3.10 or newer, standard library only. Commit your Docker work to this branch.

Not in the repository, by design:

- **The image.** Build it: `docker build -t r2s-base:0.1 -f image/Dockerfile image/`.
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

Select the back end with `--backend docker` or `R2S_BACKEND=docker`. The image defaults to `r2s-base:0.1`, or `R2S_IMAGE`.

## Goal

The same tests pass on Docker as on Apptainer:

```bash
docker build -t r2s-base:0.1 -f image/Dockerfile image/
python tests/test_units.py                                            # 14 unit tests, back end independent
R2S_BACKEND=docker python tests/run_robustness.py                     # 33 scripted tests, no model usage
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

- **A token meter.** BenchCAD puts a metering reverse proxy between the agent and the model API: one output-token budget per case, counted at the API, subagents included. Ours is an allow-list proxy that cannot read usage (the traffic is encrypted end to end). Token counts in the result row come from the agent's own report. A meter only works for API-key runs, because it has to terminate the API connection.
- **Stub-API tests for Codex.** Claude Code has one (`tests/probes/stub_anthropic.py`, used by two tests in the suite); Codex does not.
- **Subscription logins on the Docker machine.** Codex: `codex login` there (the runner copies `~/.codex/auth.json` into each trial and removes it afterwards). Claude Code: a token from `claude setup-token` in `CLAUDE_CODE_OAUTH_TOKEN` or `~/.config/r2s/claude_oauth_token` (mode 600). The host login file of Claude Code is deliberately never read.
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
