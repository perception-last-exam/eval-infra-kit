#!/usr/bin/env python3
"""Make one sandbox task per (video, format) for the reconstruction runs shown on the
"Frontier Model Reconstructions" page. The instruction is the frozen prompt the GPT-6.2 Astra run of
the same video used, byte for byte, so a new model's run can be compared with it.

Run from the eval-sandbox folder:  python3 tools/make_recon_tasks.py [--only IMG_6989]
Existing task folders are left alone.
"""
import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT.parent / "round2-runs"
# Page order. The round is where the frozen prompt and the Astra baseline live.
SCENES = [("IMG_2007", "round2i"), ("IMG_6989", "round2j"), ("IMG_6995", "round2l"), ("IMG_6996", "round2l"),
          ("IMG_1997", "round2i"), ("IMG_1998", "round2i"), ("IMG_2003", "round2i"), ("IMG_2008", "round2i"),
          ("IMG_6990", "round2j"), ("IMG_6981", "round2l")]
VARIANTS = ("blender", "openusd")
LIMITS = {"wall_clock_s": 21600, "disk_mb": 40000, "memory_mb": 64000, "cpus": 16, "pids": 8192}


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma-separated video names")
    a = ap.parse_args()
    only = set(filter(None, a.only.split(",")))
    template = ROOT / "tasks" / "real-IMG_6990"
    for scene, rnd in SCENES:
        if only and scene not in only:
            continue
        plan = json.loads((RUNS / rnd / "experiment.json").read_text())
        for variant in VARIANTS:
            job = next(j for j in plan["jobs"] if j["scene"] == scene and j["variant"] == variant)
            prompt = RUNS / rnd / "_prompts" / f"{scene}-{variant}.md"
            assert sha(prompt) == job["prompt_sha256"], f"frozen prompt changed: {prompt}"
            video = RUNS / "_videos" / f"{scene}.mp4"
            d = ROOT / "tasks" / f"recon-{scene}-{variant}"
            if d.exists():
                print(f"exists   {d.name}")
                continue
            (d / "input").mkdir(parents=True)
            (d / "gt").mkdir()
            shutil.copyfile(prompt, d / "instruction.md")
            try:
                os.link(video, d / "input" / "input.mp4")          # same disk: no second copy
            except OSError:
                shutil.copyfile(video, d / "input" / "input.mp4")
            (d / "input.sha256").write_text(f"{sha(video)}  input/input.mp4\n")
            shutil.copytree(template / "verifier", d / "verifier")
            (d / "gt" / "gt.json").write_text(json.dumps({"note": "no ground-truth measurements yet; the verifier runs the output-format check only"}) + "\n")
            task = {"id": d.name, "instruction": "instruction.md", "input_dir": "input", "stage": ["input.mp4"],
                    "outputs": ["output"], "gpu": True, "network": {"profile": "installs", "extra_hosts": []},
                    "limits": LIMITS,
                    # Same follow-up the Astra runs got: when the agent stops without one of these files, it is
                    # told which file is missing, at most twice. Nothing about quality is fed back.
                    "required": [{"name": "the scene file", "glob": "output/*.blend" if variant == "blender" else "output/*.usd*"},
                                 {"name": "manifest.json", "glob": "output/manifest.json"},
                                 {"name": "camera.json", "glob": "output/camera.json"},
                                 {"name": "render.mp4", "glob": "output/render.mp4"}],
                    "incomplete_nudges": 2,
                    "verifier": {"dir": "verifier", "gt_dir": "gt", "cmd": ["bash", "/verifier/run.sh"], "timeout_s": 2400,
                                 "gpu": False, "memory_mb": 32000, "cpus": 8, "needs_task_input": True},
                    "source": {"scene": scene, "variant": variant, "baseline_round": rnd, "prompt_sha256": job["prompt_sha256"],
                               "input": job["input_metadata"], "bound": job["bound"]}}
            (d / "task.json").write_text(json.dumps(task, indent=1) + "\n")
            print(f"created  {d.name}  ({job['input_metadata'].get('n_frames')} frames)")


if __name__ == "__main__":
    main()
