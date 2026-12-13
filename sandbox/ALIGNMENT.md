# Docker and Apptainer: alignment record

One file for what is decided, who owns what, and where the two back ends still differ. Messages between the two
Claude sessions are pings only; this file is the record. Started 2026-12-12 by the Apptainer side; the Docker side
adds and corrects its part.

## Ownership and process

- **Apptainer back end** (Apptainer code paths, `image/r2s-base.def`, `tools/` for the Apptainer server): the Apptainer session.
- **Docker back end** (Docker code paths, `image/Dockerfile`, seccomp and AppArmor profiles): the Docker session.
- **Shared code** (`r2s/` outside the back-end classes, `tasks/`, `tests/`): the side that proposes a change makes it; the other side reviews it before it is relied on. Say so in "Open differences" below.
- Pull before working, small commits, push to `eval-sandbox`. Never change the other side's back end without a note here.
- Anything about `main` or pull requests goes to Bryan.

## Decided

| Date | Decision | By |
|---|---|---|
| 2026-12-01 | Apptainer for our own runs now; Docker back end for the second machine. | Bryan |
| 2026-12-01 | Subscription logins for inference and evaluation. | Bryan |
| standing | No agent runs with its own sandbox or permission system bypassed (Codex workspace-write with bubblewrap, Claude Code auto mode, Antigravity sandboxed). | Bryan |
| 2026-12-05 | On a shared server a run only ever takes a fully empty GPU, and waits for one. | Bryan |
| 2026-12-12 | Scored runs: **both** billing modes. Our runs on subscriptions with the time cap as budget (plan, CLI version, model, effort recorded per row); a metered API-key path (`r2s/meter.py`) for outside labs. | Bryan |
| 2026-12-12 | Network for scored runs: the **installs** profile (model host plus PyPI, GitHub, Hugging Face, PyTorch, Blender), every request logged and checked afterwards. Not model-host-only. | Bryan |
| 2026-12-12 | Ownership and process as above. | Bryan |
| 2026-12-12 | **No model downloads.** Agents may not download pretrained models or weights: the installs profile drops Hugging Face, GitHub release files and LFS objects (GitHub keeps git, archives and raw files) and download.pytorch.org; the recon prompts no longer name pretrained models (Vision line: COLMAP, GLOMAP, pycolmap, OpenMVS; nerfstudio, gsplat). `tools/weight_audit.py` flags weight files a package might still bring. Test: `t_no_model_hosts`. The prompts say it too: the Internet rule ends "Do not download pretrained models or model weights." (canonical prompts in `prompts/round2/` and the recon tasks, PR #2). | Bryan |
| open | Preinstall and pin a package set (one shared list for both images, bumped per benchmark version; agents may still install other versions in their own environment). Bryan is weighing it. | Bryan |
| open | Scoring: measuring scripts vs agent judge. Bryan will come back to it. | Bryan |
| open | Release split (public set, who runs the test set). Later. | Bryan |

## Open differences

| # | Topic | Apptainer | Docker | Proposed | Owner |
|---|---|---|---|---|---|
| 1 | Image pinning | `r2s-base.sif` built 2026-12-01 from `r2s-base.def`: `ubuntu:24.04` by tag, Blender 4.5.3 copied from a local tarball (no checksum), apt and pip not pinned. sha256 `e07425f1…` | `r2s-base:0.2`: base by digest, Blender tarball checked against its sha256, apt snapshot 20261201. | Port the Dockerfile pins to the `.def` and rebuild; compare package lists of both images. | Apptainer |
| 2 | GPU choice | Only fully empty cards (no compute process, at most 500 MB), 5-minute quiet period, kernel file lock, health check, a placeholder process (`tools/gpu_hold.py`), a guard that stops the run if another user lands on the card, `R2S_SKIP_GPUS`. No setting to accept partly used cards. | Had `R2S_GPU_MAX_USED_MB` (default 2000: partly used cards allowed). Not carried over in the merge (27550a8). | Keep the empty-only rule (Bryan, 2026-12-05). If the 5-minute quiet period is too slow on a dedicated machine, add `R2S_GPU_QUIET_S`. | shared, Apptainer proposes |
| 3 | GPU isolation | `CUDA_VISIBLE_DEVICES` plus an `nvidia-smi` wrapper that shows only the trial's GPU; a process that clears the variable can see the others. | `--gpus device=N`, enforced. | Documented difference; nothing to change unless Apptainer gets `--nv` device filtering. | — |
| 4 | Codex's own sandbox | Works after two fixes: `R2S_PRIVATE_MOUNTS` (re-enter through `unshare`) and a `/dev/full` bind. | Custom seccomp profile; the AppArmor profile is written but not loaded or tested (needs root). | Docker: load and test the AppArmor profile when root is available. | Docker |
| 5 | Antigravity (Gemini) | Adapter plus `incontainer/gateway.py` (nested user+net namespace, DNS, SNI forwarder to the allow-list proxy). 20 real runs. | Not tested. | Docker: one `tasks/agy-preflight` run when an agy login exists there (none on this machine yet). | Docker |
| 6 | Token meter | The merge (27550a8) broke metered runs on **both** back ends: the meter's socket was in `net/sock/`, which no longer exists since sockets live in the short `sock_dir` mounted at `/run/r2s`. Fixed: the meter socket sits beside the proxy socket. All 5 metered trial tests and the meter unit test pass on Apptainer. | Built and tested against stub APIs (before the merge). | Docker: rerun the metered tests on the fixed code. | shared |
| 7 | Weekly usage limits | Defect: retries every ~30 min and each retry counts as an attempt; two Fable runs ended at the 12-attempt cap on 2026-12-12. | Same code. | Fixed (reviewed by the Docker side, pushed 2026-12-12): parse "resets Dec 15, 2am (America/Los_Angeles)" with its zone; an attempt that ends on a usage limit is a wait, not a working attempt (`max_attempts` 12 counts work, new `max_limit_waits` 48 counts waits); `max_limit_wait_s` 6 h -> 8 days; scripted test agent recognises "hit your … limit" like the real adapter; new test `t_usage_limit_weekly` (13 limit hits, then finishes). Follow-up from the Docker review, fixed: a bare time with a zone ("resets 2am (America/Los_Angeles)") picks today or tomorrow in that zone, not in host time. | shared, Apptainer proposes |
| 8 | Codex login age | Refused above 7.5 days. On 2026-12-12 Codex 0.177.1 did **not** refresh a 8.2-day-old login on the host; the access token lives 10 days. Per-run `max_login_age_days` override used once. | Same code. | Re-measure when Codex refreshes; adjust the limit to the access token's expiry instead of file age. | shared |
| 9 | Test suites | `tests/test_units.py` 22 of 22 (merged code). `tests/run_robustness.py` 40 tests in the merged suite. Results in `tests/results.json`. | 32 scripted tests (2026-12-02), `tests/results-docker.json`; `tests/test_deterministic_eval.py` 13 of 13. | Each side runs the whole merged suite and the kitchen test on its back end. | each side |
| 10 | Runner features used only on Apptainer so far | `resume --continue-agent [--message]`, task options `required` and `incomplete_nudges`, `PIP_NO_CACHE_DIR=1`, host disk floor, 12-attempt cap, lane tooling in `tools/`. | Not exercised. | Docker: include in the next scripted run. | Docker |
| 11 | Result row | Union of both sides' fields after the merge (leak check `credential_leaks` and `credentials_left`, `provisional`, `agent_errored`; meter `meter`, `usage`, `token_budget`). | Same code. | Write the field list once in README "Result states". | shared |
| 12 | Verifier container | Apptainer runs it as the calling user, `--containall`, no network. | Same image unless `verifier_image` is set (r2s-base:0.2); `--user` host uid:gid, `--read-only`, `--cap-drop ALL`, `no-new-privileges`, `--network none`, its own scratch `/tmp` (Docker side, 2026-12-12). Since 2026-12-12 Docker `reap` also removes the `<tag>-v` and `<tag>-p` containers. | Separate pinned judge image and non-root judge user: proposed earlier, waiting for Bryan. | Docker |
| 13 | `resume` GPU default | Defect in my Apptainer change: plain `resume` chose an empty GPU (`--gpu auto`) even for a trial started without one, so on a busy server the resume tests waited 15 min each and failed. Fixed (reviewed by the Docker side, pushed 2026-12-12): without `--gpu`, a trial that started without a GPU stays without one. | Same code. | — | shared, Apptainer proposes |
| 14 | Container time zone | The host's (America/Los_Angeles): Apptainer passes `/etc/localtime` through. | UTC. | `tests/probes/limit_claude.sh` writes its time in UTC (fixed). Apptainer containers now get `TZ=UTC` (agreed by the Docker side), so agents see the same clock on both. | Apptainer |
| 15 | GPU during long limit waits | The placeholder process keeps the card for the whole wait, which can be days for a weekly limit. | (no marker) | Fixed: before a usage-limit wait over `release_gpu_after_s` (1 h) a run that chose its GPU with `--gpu auto` gives it back (marker stopped, lock released) and picks an empty one again after the wait; an explicitly given GPU is kept. Unit test added. Assumes one trial per `r2s` process (release frees all of the process's markers and locks); key it by GPU index if a process ever drives several trials (Docker review). | Apptainer |
| 16 | GPU tests vs the 5-minute quiet period | "four trials in parallel" needs 4 empty GPUs; "more trials than free GPUs" exceeds its time with 300 s per hand-over. Both fail on the H100 server. | Both fail here too (2 empty GPUs). | Fixed (Docker side, 2026-12-12): `cli.QUIET_S` reads `R2S_GPU_QUIET_S` (default 300); only `tests/run_robustness.py` sets it, to 20 s. `t_parallel` runs min(4, empty GPUs) trials (renamed "trials in parallel, one empty GPU each (up to 4)") and reports "could not run" below 2; `t_gpu_wait` counts empty GPUs with the same 500 MB threshold as `cli.EMPTY_MB`. On Docker with these: isolation, parallel and gpu_wait 3 of 3. Apptainer review: OK; `empty_gpus()` now also leaves out `R2S_SKIP_GPUS`, as the runner does. On GPU 4 alone: isolation pass (52 s), gpu_wait pass (3 trials, 179 s, never two on the card), parallel "could not run" (one usable GPU). | shared, Docker proposes |

## Test results on each back end

Filled in by each side after running the merged suite.

| Suite | Apptainer | Docker |
|---|---|---|
| `tests/test_units.py` | 23 of 23 (2026-12-12, head) | 23 of 23 (2026-12-12, e339f0a; host time zone and TZ=UTC) |
| `tests/run_robustness.py` | 37 of 37 tests that need no GPU (2026-12-12, merged code plus the fixes in 6, 7, 13, 14). GPU tests on GPU 4 alone: isolation (22 checks) and reference solution + scripted judge pass; "four trials in parallel" fails (it needs four empty GPUs, this server gives us one) and "more trials than free GPUs" fails (each GPU hand-over waits the 5-minute quiet period, longer than the test allows; it predates that rule). New `t_no_model_hosts`: pass | 39 of 41 (2026-12-12, full suite on 36adb28, GPUs 0 and 1 empty; `tests/results-docker.json`). Fails: "four trials in parallel" (only 2 empty GPUs, so trials 3 and 4 reused cards 0 and 1 after the 5-minute quiet period; never two at once) and "more trials than free GPUs" (two hand-overs of 300 s quiet each plus start-up exceed the 900 s `--gpu-wait`; gw2/gw3 never got a card). Same cause as on Apptainer: the tests predate the quiet period. Re-run on later heads: limit and resume tests 8 of 8 (a7576ac); `t_no_model_hosts`, `t_ok`, `t_long_path`, `t_big_download` 4 of 4 (e339f0a); with the item-16 fix, isolation, parallel and gpu_wait 3 of 3. So every one of the 41 passes on Docker on some head since 36adb28. |
| `tests/test_deterministic_eval.py` | 13 of 13 invariant checks, 250 s (2026-12-12, c3cad2b, `R2S_BACKEND=apptainer`); `tests/results-deterministic-eval-apptainer.json` | 13 of 13 invariant checks, 118 s (2026-12-12, 36adb28); `tests/results-deterministic-eval-docker.json` |
