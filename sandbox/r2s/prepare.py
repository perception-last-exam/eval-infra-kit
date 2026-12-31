"""Turn one collected scene into a task the sandbox can run.

  python -m r2s prepare <scene folder> [--variant any|blender|openusd] [--out <task folder>] [--normalize image|host]

The scene folder is what a collector hands in (docs/data-format.md): `scene.json` plus the phone video it names in
`input_video`. The task folder this writes (default `tasks/<scene_id>-<variant>/`):

  instruction.md      the inference prompt (prompts/inference_prompt_template.md); the same for every scene
  input/input.mp4     the video, normalised by tools/normalize_video.py: the only file the agent is given
  input.sha256        the hash of that input; a changed input makes a run "invalid"
  verifier/           the output-format check (tools/check_output.py), run after the agent stops
  judge_prompt.md     the judge prompt (prompts/generated/judge_prompt.md, no set-of-mark image)
  gt/queries.json     the scene's measurements with their ground truth; read by the scorer, never by an agent
  task.json           limits, network, GPU, and where every file came from (hashes)

The agent's container sees only input/ (at /task); gt/ is mounted only for the verifier. `r2s run --task <task
folder>` runs a model on it, and `r2s judge <trial>` measures the result and scores it against gt/queries.json.
"""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .backends import ContainerSpec, Mount, get_backend

ROOT = Path(__file__).resolve().parent.parent          # the sandbox folder
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
VIDEO_EXT = (".mov", ".mp4", ".m4v")
ERROR_BOUND = re.compile(r"(\d+(\.\d+)?%|exact|abs:\d+(\.\d+)?)")
# The benchmark's protocol: 2 hours of agent time per run. Change them per task with --limits.
LIMITS = {"wall_clock_s": 7200, "disk_mb": 100000, "memory_mb": 64000, "cpus": 16, "pids": 8192}
VERIFIER = {"dir": "verifier", "gt_dir": "gt", "cmd": ["bash", "/verifier/run.sh"], "timeout_s": 2400, "gpu": False,
            "memory_mb": 32000, "cpus": 8, "needs_task_input": True}


def kit_dir():
    """The repo checkout: prompts/ and tools/ live next to the sandbox folder (or where $R2S_KIT points)."""
    k = Path(os.environ.get("R2S_KIT") or ROOT.parent).resolve()
    need = [k / "prompts" / "build_prompts.py", k / "tools" / "normalize_video.py", k / "tools" / "check_output.py"]
    missing = [str(p) for p in need if not p.is_file()]
    if missing:
        raise SystemExit(f"cannot find {', '.join(missing)}: run from a checkout of the repo, or set R2S_KIT to one")
    return k


def _prompts_module(kit):
    spec = importlib.util.spec_from_file_location("r2s_build_prompts", kit / "prompts" / "build_prompts.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _kit_commit(kit):
    try:
        out = subprocess.run(["git", "-C", str(kit), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        dirty = subprocess.run(["git", "-C", str(kit), "status", "--porcelain", "prompts", "tools"], capture_output=True,
                               text=True, timeout=10).stdout.strip()
        return out.stdout.strip() + ("+uncommitted prompt/tool changes" if dirty else "") if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def find_video(scene_dir, scene):
    """The video the record names (inside the scene folder), or the only video in input/."""
    rel = scene.get("input_video")
    if rel:
        p = (scene_dir / rel).resolve()
        if scene_dir.resolve() not in p.parents:
            raise SystemExit(f"input_video {rel!r} points outside the scene folder")
        if not p.is_file():
            raise SystemExit(f"input_video {rel!r} not found in {scene_dir}")
        return p
    found = [p for p in sorted((scene_dir / "input").glob("*")) if p.suffix.lower() in VIDEO_EXT and p.is_file()]
    if len(found) != 1:
        raise SystemExit(f"scene.json names no input_video and input/ holds {len(found)} videos; set input_video")
    return found[0]


def judge_queries(scene, prompts):
    """gt/queries.json for r2s judge: one phrase per measurement plus its ground truth."""
    out, seen = [], set()
    for i, q in enumerate(scene.get("queries") or [], 1):
        qid = str(q.get("query_id") or q.get("id") or f"q{i}")
        if not SAFE_ID.fullmatch(qid) or qid in seen:
            raise SystemExit(f"query id {qid!r} is repeated or has characters other than letters, digits, . _ -")
        seen.add(qid)
        what = (q.get("what_to_measure") or "").strip() or prompts.compose_what(q)
        bound = str(q.get("error_bound") or "10%").strip()
        if not ERROR_BOUND.fullmatch(bound):
            raise SystemExit(f"query {qid}: error_bound {bound!r} is not 'N%', 'exact' or 'abs:X'")
        if q.get("gt_value") == 0 and bound.endswith("%"):
            raise SystemExit(f"query {qid}: the true value is 0, so {bound} of it is 0 too; give error_bound as 'abs:X' or 'exact'")
        out.append({"id": qid, "group": q.get("metric_domain"), "what_to_measure": what,
                    "expected": q.get("gt_value"), "unit": (str(q["gt_unit"]).strip() if q.get("gt_unit") is not None else None),
                    "error_bound": bound})
    return out


def normalize(video, dst, kit, how, backend_name, image, log):
    """tools/normalize_video.py, inside the image (the same ffmpeg for everyone) or with the host's ffmpeg."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if how == "host":
        cmd = [sys.executable, str(kit / "tools" / "normalize_video.py"), str(video), str(dst)]
        with open(log, "a") as f:
            rc = subprocess.run(cmd, stdout=f, stderr=f, timeout=3600).returncode
    else:
        backend = get_backend(backend_name)
        # A host folder that is not mounted, for whatever the back end keeps outside the container (Docker's
        # env file); next to the task being written, never in the caller's current folder (Docker side's review).
        scratch = tempfile.mkdtemp(prefix=".prepare-scratch-", dir=str(dst.parent.parent))
        spec = ContainerSpec(name=f"r2s-prepare-{os.getpid()}", image=image, network="none", workdir="/out",
                             cmd=["python3", "/kit/normalize_video.py", f"/in/{video.name}", "/out/input.mp4"],
                             mounts=[Mount(str(video.parent), "/in", ro=True), Mount(str(dst.parent), "/out"),
                                     Mount(str(kit / "tools"), "/kit", ro=True)],
                             cpus=8, memory_mb=16000, pids=4096, scratch=scratch)
        try:
            with open(log, "a") as f:
                proc = backend.start(spec, f, f)
                try:
                    rc = proc.wait(timeout=3600)
                except subprocess.TimeoutExpired:
                    backend.stop(proc, spec)
                    rc = -1
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
    if rc != 0 or not dst.is_file() or dst.stat().st_size == 0:
        raise SystemExit(f"normalising the video failed (exit {rc}); see {log}")


def prepare(scene_path, variant="any", out=None, how="image", backend_name="apptainer", image=None, limits=None, force=False):
    kit = kit_dir()
    prompts = _prompts_module(kit)
    scene_path = Path(scene_path).resolve()
    scene_dir, scene_json = (scene_path, scene_path / "scene.json") if scene_path.is_dir() else (scene_path.parent, scene_path)
    if not scene_json.is_file():
        raise SystemExit(f"no scene.json in {scene_dir}")
    scene = json.loads(scene_json.read_text())
    sid = str(scene.get("scene_id") or "")
    if not SAFE_ID.fullmatch(sid):
        raise SystemExit(f"scene_id {sid!r} is missing or has characters other than letters, digits, . _ -")
    if variant not in prompts.VARIANTS:
        raise SystemExit(f"variant must be one of {', '.join(prompts.VARIANTS)}")
    if "scope" in scene:   # older scenes keep this field; there is no reconstruction bound, so it is never used
        print("note: the `scope` field in scene.json (the old reconstruction bound) is ignored; the model rebuilds every "
              "object and surface visible in the video", file=sys.stderr)
    video = find_video(scene_dir, scene)
    instruction = prompts.fill_solver(variant)
    queries = judge_queries(scene, prompts)

    out = Path(out).resolve() if out else ROOT / "tasks" / f"{sid}-{variant}"
    if out.exists() and not force:
        raise SystemExit(f"{out} exists; give --force to replace it (the old folder is kept beside it)")
    part = out.with_name(out.name + ".part")
    shutil.rmtree(part, ignore_errors=True)
    (part / "verifier").mkdir(parents=True)
    (part / "gt").mkdir()
    log = part / "prepare.log"
    t0 = time.time()
    normalize(video, part / "input" / "input.mp4", kit, how, backend_name, image, log)

    (part / "instruction.md").write_text(instruction)
    judge_src = kit / "prompts" / "generated" / "judge_prompt.md"
    shutil.copyfile(judge_src, part / "judge_prompt.md")
    (part / "gt" / "queries.json").write_text(json.dumps(queries, indent=1) + "\n")
    shutil.copyfile(kit / "tools" / "check_output.py", part / "verifier" / "check_output.py")
    shutil.copyfile(ROOT / "r2s" / "verifier" / "format_check.sh", part / "verifier" / "run.sh")
    (part / "input.sha256").write_text(f"{sha(part / 'input' / 'input.mp4')}  input/input.mp4\n")
    task = {
        "id": out.name, "instruction": "instruction.md", "input_dir": "input", "stage": ["input.mp4"],
        "outputs": ["output"], "gpu": True, "network": {"profile": "installs", "extra_hosts": []},
        "limits": {**LIMITS, **(limits or {})}, "verifier": VERIFIER,
        "source": {
            "scene_id": sid, "scene_json_sha256": sha(scene_json), "video": video.name, "video_sha256": sha(video),
            "inference_prompt": f"prompts/generated/inference_prompt_{variant}.md",
            "inference_prompt_sha256": sha(part / "instruction.md"),
            "judge_prompt": "prompts/generated/judge_prompt.md", "judge_prompt_sha256": sha(part / "judge_prompt.md"),
            "check_output_sha256": sha(part / "verifier" / "check_output.py"),
            "kit_commit": _kit_commit(kit), "normalized": how, "prepared": time.strftime("%Y-%m-%dT%H:%M:%S"),
        },
    }
    if queries:
        task["judge"] = {"prompt": "judge_prompt.md", "queries": "gt/queries.json", "gpu": False,
                         "network": {"profile": "model"}}
    (part / "task.json").write_text(json.dumps(task, indent=1) + "\n")
    if out.exists():
        os.replace(out, out.with_name(f"{out.name}.replaced-{time.strftime('%m%d-%H%M%S')}"))
    os.replace(part, out)
    return {"task": str(out), "scene_id": sid, "variant": variant, "measurements": len(queries),
            "scored_measurements": sum(1 for q in queries if q["expected"] is not None),
            "prepare_seconds": round(time.time() - t0, 1)}
