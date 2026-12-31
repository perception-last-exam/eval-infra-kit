#!/usr/bin/env python3
"""Export an r2s task (made by `python -m r2s prepare`) as a Harbor task (harborframework.com, task schema 1.4).

Labs that already run Terminal-Bench 4.1 can then run our scenes with the tool they have:
    harbor run -p <exported task dir> --agent codex --model openai/<model> -e docker

The Harbor task keeps the r2s task's prompt, image, limits and network rule:
  environment/  the agent's image: FROM the r2s base image (pin it by registry digest for a release) and the staged
                input (the video) in /work, where the prompt tells the agent to work. No /task copy: as root the agent
                could write it anyway, and grading uses the verifier's own copy of the video. Root, as in Harbor and
                Terminal-Bench 4.1. Thread pools sized to the CPU limit (ALIGNMENT item 19).
  task.toml     the agent phase may reach the install hosts only (Harbor adds the agent's own model host itself);
                setup is public so an installed agent can download itself; the verifier has no network.
  tests/        a separate verifier image: the output-format check (check_output.py) on /work/output, which reaches it
                as a declared artifact. Reward 1 when the check finds no errors, else 0. Ground truth never enters the
                Harbor task: the measurements are judged centrally by us with `r2s judge` on the collected artifacts
                (decision 5, 2026-12-14). See harbor/to_r2s_trial.py.
  solution/     optional (--solution): a stored reconstruction copied into /work/output, to test the pipeline.

Usage:
  python harbor/export.py <r2s task dir> --out <harbor task dir> --image <image ref> [--cpu] [--solution <output dir>]
"""
import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT / "sandbox"))
from r2s.trial import PROFILES  # noqa: E402  the same install hosts as r2s's "installs" profile

THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_MAX_THREADS",
               "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "RAYON_NUM_THREADS")


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def toml_str(s):
    return json.dumps(str(s))          # a JSON string is a valid TOML basic string


def export(src, out, image, cpu=False, solution=None, org="perception-last-exam", gpu_type="H100"):
    src, out = Path(src).resolve(), Path(out).resolve()
    t = json.loads((src / "task.json").read_text())
    lim = t["limits"]
    stage = t.get("stage", [])
    inputs = sorted(p.name for p in (src / t.get("input_dir", "input")).iterdir() if p.is_file())
    if out.exists():
        raise SystemExit(f"{out} exists; remove it or choose another --out")
    for d in ("environment/input", "tests", "solution"):
        (out / d).mkdir(parents=True)
    scene = t.get("source", {}).get("scene_id", t["id"])
    net = t.get("network", {})
    if net.get("profile") not in ("installs", "model", "none"):
        raise SystemExit(f"network profile {net.get('profile')!r} has no Harbor equivalent here")
    hosts = [h for h in PROFILES.get(net["profile"], []) + net.get("extra_hosts", [])]
    if any(h.startswith(".") for h in hosts):           # r2s writes ".example.com" for a whole domain
        hosts = [("*" + h) if h.startswith(".") else h for h in hosts]
    gpus = 0 if cpu or not t.get("gpu") else 1
    # Official runs use one H100 80 GB. Cloud environments (Modal, GKE, Daytona) start that card from gpu_types;
    # Docker and Apptainer cannot choose a card type and ignore it. "any" leaves the line out (internal tests).
    gpu_line = f'gpu_types = ["{gpu_type}"]  # official runs: one H100 80 GB; other cards are for internal tests only\n' \
        if gpus and gpu_type.lower() != "any" else ""
    cpus = int(lim["cpus"])

    # ---- instruction: the r2s prompt as it is
    shutil.copyfile(src / t["instruction"], out / "instruction.md")

    # ---- the agent's environment
    for name in inputs:
        shutil.copyfile(src / t.get("input_dir", "input") / name, out / "environment" / "input" / name)
    lines = [f"# The agent's image for {scene}: the r2s base image plus this scene's input. Written by harbor/export.py.",
             f"FROM {image}"]
    lines += [f"COPY input/{n} /work/{n}" for n in stage]
    lines += ["RUN mkdir -p /work/output",
              "WORKDIR /work",
              "ENV " + " ".join(f"{k}={cpus}" for k in THREAD_VARS),
              # pip's download cache is a second copy of every package (about 6.5 GB after a PyTorch install), counted
              # against the disk limit for nothing; off on every back end, cloud ones included.
              "ENV PIP_NO_CACHE_DIR=1"]
    (out / "environment" / "Dockerfile").write_text("\n".join(lines) + "\n")

    # ---- the verifier: format check only, separate image, no network, no ground truth
    shutil.copyfile(src / t["verifier"]["dir"] / "check_output.py", out / "tests" / "check_output.py")
    video = next((n for n in inputs if n.endswith(".mp4")), None)
    if video:
        shutil.copyfile(src / t.get("input_dir", "input") / video, out / "tests" / video)
    (out / "tests" / "Dockerfile").write_text("\n".join([
        "# The verifier's image (separate from the agent's): the output-format check and the input video it compares",
        "# against. No ground truth: the measurements are judged centrally afterwards. Written by harbor/export.py.",
        f"FROM {image}",
        "COPY check_output.py test.sh /tests/",
        *( [f"COPY {video} /tests/{video}"] if video else [] ),
        "RUN chmod -R go-w /tests && chmod +x /tests/test.sh",
        "WORKDIR /tests"]) + "\n")
    (out / "tests" / "test.sh").write_text(f"""#!/bin/bash
# Output-format check of what the agent delivered in /work/output (a declared artifact, sanitized by Harbor).
# reward.json: format_ok = 1 when check_output.py reports no errors, else 0. The measurements are judged centrally.
set -u
mkdir -p /logs/verifier
SUB=/work/output
if [ ! -d "$SUB" ] || [ -z "$(ls -A "$SUB" 2>/dev/null)" ]; then
  echo '{{"format_ok": 0}}' > /logs/verifier/reward.json
  echo '{{"why": "output/ is missing or empty"}}' > /logs/verifier/details.json
  exit 0
fi
cp -r "$SUB" /tmp/output                    # the checker may write next to the files it opens
timeout {int(t['verifier'].get('timeout_s', 2400)) - 120} python3 /tests/check_output.py /tmp/output {('--video /tests/' + video) if video else ''} --json > /tmp/check.json 2> /tmp/check.err
rc=$?; echo "checker exit: $rc"; tail -3 /tmp/check.err
# Ran out of time, or a tool is missing: our failure, not the model's. No result is written, so the trial stays unscored.
case $rc in 124|126|127|137) exit 1;; esac
python3 - <<'PY'
import json
try:
    c = json.load(open("/tmp/check.json"))
    errs, warns = c.get("errors", []), c.get("warnings", [])
    ok = 0 if errs else 1
    details = {{"errors": errs[:50], "warnings": warns[:50], "info": c.get("info")}}
except Exception as e:
    ok, details = 0, {{"why": f"checker gave no readable report ({{type(e).__name__}})"}}
json.dump({{"format_ok": ok}}, open("/logs/verifier/reward.json", "w"))
json.dump(details, open("/logs/verifier/details.json", "w"), indent=1)
PY
""")
    (out / "tests" / "test.sh").chmod(0o755)

    # ---- optional oracle: a stored reconstruction
    if solution:
        sol = Path(solution).resolve()
        shutil.copytree(sol, out / "solution" / "output", symlinks=False)
        (out / "solution" / "solve.sh").write_text("#!/bin/bash\n# Oracle for pipeline tests: a stored reconstruction of this scene, "
                                                   "copied into the agent's output folder.\nset -e\nmkdir -p /work/output\n"
                                                   "cp -r /solution/output/. /work/output/\n")
        (out / "solution" / "solve.sh").chmod(0o755)
    else:
        shutil.rmtree(out / "solution")

    # ---- task.toml
    keywords = ["3d-reconstruction", "video", "blender", "openusd", "perception"]
    toml = f"""# {scene}: one Perception's Last Exam scene, exported from an r2s task by harbor/export.py.
schema_version = "1.4"
# No `exclude`: with one, Harbor 0.27.0 collects the folder as a tar and a single link pointing outside it aborts the
# whole extraction (LinkOutsideDestinationError), so the run's entire output is lost. Without it, links are kept as
# links on the host and skipped one by one on the way to the verifier. Blender's backups (*.blend1) come along.
artifacts = [{{ source = "/work/output" }}]

[task]
name = {toml_str(f"{org}/{scene}")}
version = "0.1.0"
description = {toml_str(f"Reconstruct the scene in one phone video as a metric 3D scene (Blender, OpenUSD or glTF), with a manifest, the camera path and a render. Measurements are judged centrally; the reward here is the output-format check only.")}
keywords = {json.dumps(keywords)}

[metadata]
category = "3d-reconstruction"
scene_id = {toml_str(scene)}
r2s_task_id = {toml_str(t["id"])}
input_sha256 = {toml_str(sha256(src / t.get("input_dir", "input") / video) if video else "")}
prompt_sha256 = {toml_str(sha256(out / "instruction.md"))}
grading = "format check here; measurements judged centrally (r2s judge)"

[agent]
timeout_sec = {float(lim["wall_clock_s"])}
# While the agent works: the install hosts only (PyPI, GitHub, Blender downloads). Harbor adds the agent's own model
# host. No model downloads: Hugging Face and other weight hosts are not on the list (r2s "installs" profile).
network_mode = "{'allowlist' if net['profile'] != 'none' else 'no-network'}"
allowed_hosts = {json.dumps(hosts)}

[environment]
build_timeout_sec = 1800.0
os = "linux"
cpus = {cpus}
memory_mb = {int(lim["memory_mb"])}
storage_mb = {int(lim.get("disk_mb", 100000))}  # only stops a runaway writer; real runs used up to about 25 GB. A stop for disk is never scored
gpus = {gpus}
{gpu_line}network_mode = "public"           # setup only: an installed agent downloads itself before the agent phase

[verifier]
timeout_sec = {float(t["verifier"].get("timeout_s", 2400))}
network_mode = "no-network"
environment_mode = "separate"    # its own image, built from tests/; the agent never sees it

[verifier.environment]
build_timeout_sec = 1800.0
os = "linux"
cpus = {int(t["verifier"].get("cpus", 4))}
memory_mb = {int(t["verifier"].get("memory_mb", 16000))}
gpus = 0
network_mode = "no-network"
"""
    (out / "task.toml").write_text(toml)
    return {"task": str(out), "scene": scene, "gpus": gpus, "allowed_hosts": hosts, "inputs": inputs, "stage": stage,
            "solution": bool(solution)}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("task", help="an r2s task folder (python -m r2s prepare ...)")
    ap.add_argument("--out", required=True, help="the Harbor task folder to write")
    ap.add_argument("--image", required=True, help="the r2s base image, e.g. r2s-base:0.3.2 or repo@sha256:<digest> for a release")
    ap.add_argument("--cpu", action="store_true", help="no GPU (gpus = 0), for a CPU-only variant")
    ap.add_argument("--gpu-type", default="H100", help='the card the task asks for (task.toml gpu_types; default H100, '
                    'the official card); "any" leaves it out, for internal tests on other cards such as A6000, A100 or L40S')
    ap.add_argument("--solution", default="", help="a stored output/ folder to ship as the oracle (pipeline tests only)")
    ap.add_argument("--org", default="perception-last-exam")
    a = ap.parse_args()
    print(json.dumps(export(a.task, a.out, a.image, a.cpu, a.solution or None, a.org, a.gpu_type)))


if __name__ == "__main__":
    main()
