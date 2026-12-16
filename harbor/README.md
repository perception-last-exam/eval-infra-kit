# Harbor export (pilot, 2026-12-14)

Labs that run Terminal-Bench 4.1 already have Harbor, its agent adapters, API keys and cloud sandboxes. These two
scripts let them run our scenes with that tool, and let us judge their runs centrally.

```
# 1. Make an r2s task from a collected scene, then export it as a Harbor task (no ground truth goes in)
python -m r2s prepare examples/collected-scene/demo-yuzhou-s01 --out /path/r2s-tasks/demo-yuzhou-s01      # in sandbox/
python harbor/export.py /path/r2s-tasks/demo-yuzhou-s01 --out /path/harbor-tasks/demo-yuzhou-s01 --image r2s-base:0.3.1
harbor lint /path/harbor-tasks/demo-yuzhou-s01

# 2. A lab runs it (any Harbor back end with GPUs and allow-lists: Docker, Modal, Beam, Daytona, ...)
harbor run -p /path/harbor-tasks/demo-yuzhou-s01 -a codex -m openai/<model> -e docker
#    with a ChatGPT subscription login instead of an API key, Harbor cannot tell the model host: add it
#    --ae CODEX_FORCE_AUTH_JSON=1 --allow-agent-host chatgpt.com --allow-agent-host auth.openai.com

# 3. We judge the returned run centrally, against the private ground truth
python harbor/to_r2s_trial.py <harbor trial dir> --task /path/r2s-tasks/demo-yuzhou-s01 --out /path/central/<run>
python -m r2s judge /path/central/<run> --agent codex --model <judge model>      # in sandbox/
```

What the exported task keeps from the r2s task:

| r2s | Harbor task |
|---|---|
| inference prompt | `instruction.md`, unchanged |
| image, video staged in `/work` | `environment/Dockerfile`: `FROM` the base image (pin `repo@sha256:…` for a release); no `/task` copy (root could write it; grading uses the verifier's own copy) |
| limits (CPUs, memory, disk, GPU, wall clock) | `task.toml` `[environment]` and `[agent] timeout_sec`; `--cpu` exports a GPU-less variant |
| "installs" network profile | `[agent] network_mode = "allowlist"` with the same six hosts; Harbor adds the agent's model host |
| separate, no-network verifier | `tests/Dockerfile` (separate image), `network_mode = "no-network"` |
| output-format check (`check_output.py`) | `tests/test.sh`, reward `format_ok` 1 or 0 in `/logs/verifier/reward.json` |
| measurements judged by `r2s judge` | not in the Harbor task: `to_r2s_trial.py`, then `r2s judge`, run by us |

Agents run the way Harbor runs them (their own sandboxes off, root), which is how r2s runs them too since
2026-12-14.

Notes from the first Docker run (2026-12-14, Docker side):
- The example video is not in git (see `examples/README.md`); the first run used a synthetic stand-in, so it tested the
  plumbing only.
- The allow-list starts with the agent phase. Setup is public by design, so an installed agent can download itself.
  In the agent phase PyPI and GitHub answered and Hugging Face, download.pytorch.org and example.com were refused.
- On a shared host, `gpus = 1` takes the first GPU even if someone is using it. Pass an overlay that names an empty
  card, `--extra-docker-compose gpu.yaml` (Harbor then drops its own `count: 1`; the verifier has no GPU anyway).
  For runs that need no GPU (oracle, nop), `--override-gpus 0` is simpler. Dedicated nodes need neither.
  ```yaml
  services:
    main:
      deploy:
        resources:
          reservations:
            devices:
              - driver: nvidia
                device_ids: ["3"]
                capabilities: [gpu]
  ```
- The artifact is the whole `/work/output`, with no `exclude` (changed 2026-12-15). With an `exclude`, Harbor 0.27.0
  collects the folder as a tar, and one link pointing outside it aborts the extraction: the whole output was lost in
  a test. Blender's backups (`*.blend1`) now come back too.
- What to send back for judging: `artifacts/` and `result.json` of each trial. Codex session logs carry the
  ChatGPT account id (not a credential); we read only `artifacts/work/output`.

A stored reconstruction can be shipped as the oracle with `--solution <output dir>` for pipeline tests; never publish one.

Checked so far:
- Apptainer server (no Docker): `harbor lint` passes on three exported scenes; the s04 oracle passes the format check
  against the newly prepared video; `to_r2s_trial.py` skips a planted symlink; `r2s judge` with a scripted judge scores
  the converted trial against the ground truth.
- Docker host, harbor 0.27.0 (synthetic video): nop gives `format_ok` 0 ("output/ is missing or empty"); a real Codex
  run (gpt-6-luna, low) installed itself during setup (53 s), worked 7 min, and its output came back as an artifact
  and was checked in the separate verifier (20 s); allow-list held; GPU visible; `to_r2s_trial.py` + scripted judge
  scored it. Not yet run: the oracle (`format_ok` 1) on Docker.

## Harbor on a server without Docker (`r2s_harbor`, 2026-12-15)

Harbor's own `singularity` back end cannot run this task: it refuses per-phase network rules, needs a prebuilt
`docker_image`, has no GPU, and stops every agent command after 600 s. `r2s_harbor` adds the missing parts as Harbor
plug-ins; Harbor itself is unchanged.

| Module | What it does |
|---|---|
| `r2s_harbor/env.py` (`ApptainerEnvironment`) | A `--fakeroot` Apptainer container in a `systemd-run --user --scope` (memory, CPU and process limits; an out-of-memory kill ends the process, not the container). Root inside has Docker's default capabilities only. No network except through a host proxy (`egress.py`) that applies Harbor's rule for each phase: public, allow-list or none; the policy file is on the host only. One GPU (`--ek gpu=N`, or `gpu=auto` to wait for an empty one through r2s's picker): only that card's device file is in the container (`sandbox/r2s/nvbinds.py`), so it is the only GPU there, as index 0. The task's Dockerfile is applied step by step, its `FROM` mapped to a `.sif` by `image_map`. Disk: the writable layer, `/tmp` included, is an ext3 image of `storage_mb` (a full disk, "No space left on device"); `/dev/shm` counts as memory; Harbor's writable bind mounts are watched. Outputs read from the writable layer if the container died. |
| `r2s_harbor/execd.py` | Command server inside the container: no per-command time cap; the process group is killed when Harbor cancels. At every network-policy switch it stops everything the agent started, daemons included (it is a child subreaper). The host refuses to talk to it if its socket was replaced. |
| `r2s_harbor/watchdog.py` | Stops the container and removes its scratch if the Harbor process itself is killed. |
| `r2s_harbor/agents.py` | `LimitWaitCodex`, `LimitWaitClaudeCode`: wait out a subscription usage limit and resume the same session; `R2S_HARBOR_ACTIVE_S` caps the working time. `AntigravityLogin`: Antigravity with a Google sign-in; its web search and browser tools are refused. |

```
export HARBOR_TELEMETRY=off PYTHONPATH=<kit>/harbor
harbor run -p <harbor task> -e r2s_harbor.env:ApptainerEnvironment --ek auto_mounting=true \
  --ek image_map=r2s-base:0.3.1=<path>/r2s-base.sif --ek gpu=auto \
  -a r2s_harbor.agents:LimitWaitCodex -m openai/<model> --ak version=<pinned Codex version> \
  --ae CODEX_FORCE_AUTH_JSON=1 --allow-agent-host chatgpt.com --allow-agent-host auth.openai.com
```

**Disk (2026-12-15).** Exported tasks ask for `storage_mb = 100000`: generous on purpose, since the limit only stops a
runaway writer and is never part of the challenge; real runs used up to about 25 GB. The container's writable layer
and `/tmp` are in the trial's folder on disk (before, in `/dev/shm`, every file also counted as memory). A trial is
stopped with `StorageLimitExceededError` over the limit, or `HostDiskLowError` when the disk under it has under
`host_free_mb` (default 3000) free. Harbor still records a reward for such a trial; ignore it: `to_r2s_trial.py`
marks it as stopped for disk and `r2s judge` scores nothing for it. Run it again with a larger
`--override-storage-mb`, or once there is room. On a cloud service whose disk is smaller than 100 GB, lower it with
`--override-storage-mb`. pip keeps no download cache (`ENV PIP_NO_CACHE_DIR=1` in the exported image).

Checked on the H100 server (Harbor 0.27.0): isolation, the allow-list per phase, CPU, memory and disk limits,
commands longer than 10 minutes, agent timeouts, 2 GB outputs, all three agents, the s04 oracle (`format_ok` 1, same
files, same central judge answers), regrade, resume (restarts the trial from zero), and clean-up after a killed run.
Codex, Antigravity and Claude Code each reconstructed IMG_2835 through it and through r2s; Codex and Antigravity
passed the format check in both. Unit tests: `PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_limit_wait.py`
and `.../test_env_gpu.py`.

Attack checks, 2026-12-15 (Harbor's oracle agent on two probe tasks; a root "agent" inside):

| Attack | Result |
|---|---|
| Rewrite the network policy to public (`/run/hb/policy.json`) | No effect: the policy is on the host only; example.com still refused, PyPI 200. Before this fix the proxy would have read the rewritten file |
| Leave a `setsid` daemon and a double-forked one writing to `output/` and calling example.com | Stopped at the end of the agent phase (4 processes, 0 left); their last write 0.5 s before the agent ended; no request after the switch to public |
| Write 3 GB with `storage_mb = 1000`, on `/work` and in `/tmp` | "No space left on device" at 961 MB, both places; writing works again after deleting |
| List or use other GPUs | One device file, `nvidia-smi` and torch see one H100, the trial's (host GPU 6) |
| `mount`, `ptrace` the command server, read its environment | Refused (capabilities as Docker's default: `CapEff 00000000a80425fb`; the server is non-dumpable) |
| Replace the command socket with a fake server | Run stops with `TamperedError`; nothing is sent to the fake server |

## Docker with the measured gaps closed (`r2s_harbor.docker_env`, 2026-12-15)

Same idea for Docker hosts: a subclass of Harbor's own Docker environment, selected with
`-e r2s_harbor.docker_env:SaferDockerEnvironment`; Harbor itself is unchanged.

| Gap measured with stock Harbor on Docker | In `SaferDockerEnvironment` |
|---|---|
| DNS and ping reach the internet in the no-network phase | The sidecar image is Harbor's plus one nftables table (`sidecar/network-policy`): ICMP dropped in allow-list and no-network, DNS dropped in no-network |
| DNS answers any name in the allow-list phase (data can leave as DNS queries) | Every DNS packet for Docker's resolver, whatever the port, goes to a filter in the sidecar (`sidecar/gost-dns.yaml`, Harbor's own gost binary) that answers only names on Harbor's allow-list file; other names never leave (`tests/sidecar_probe/run_dns.sh`). In the no-network phase nothing answers DNS: port 53 and the filter's port are dropped |
| No process-count limit; `storage_mb` not applied | `pids_limit` (default 16384); a hard disk quota (`storage_opt`) where the host's Docker supports one (tested once per host), else the writable layer is watched, sooner as it nears the limit (1 s to 30 s); log bind mounts watched too; over the limit every process is killed, output kept |
| Agent processes keep running after the agent phase, into artifact collection and the verifier | Every process except the keep-alive is stopped (frozen, then killed) at each network-policy switch |
| `gpus = 1` takes the first card, even a busy one | `--ek gpu=N`, or `gpu=auto`: a card with no process at two looks, locked per trial |
| One link pointing out of `output/` loses the files after it | Output copied as a tar stream; bad members skipped one by one, the rest kept |
| A killed Harbor leaves its containers running | `docker_watchdog.py` removes the trial's containers and networks |
| Stock `-a antigravity-cli` keeps `search_web` | `-a r2s_harbor.agents:AntigravityNoWeb` (API key, web tools refused) |

Not fixable from outside Harbor: resume after a crash restarts the trial. Tests: `harbor/tests/test_docker_env.py`
(no Docker needed), `harbor/tests/sidecar_probe/run.sh` and `run_dns.sh` (the rules on a real kernel), and
`harbor/tests/test_agents_noweb.py`. The Docker side's live test (ALIGNMENT item 25) covered everything up to the
storage fix; the DNS filter, the quota and the leftover stop are new since and await a live test on Docker (item 27).
