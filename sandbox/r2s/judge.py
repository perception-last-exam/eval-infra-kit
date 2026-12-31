"""Agent judge: evaluation that runs on an agent CLI (and so on a subscription login) instead of an API key.

One judge run answers one question about a finished trial's submission, in its own container:
  - it sees the submission read-only at /work/submission and the question;
  - it never sees the expected value, the other questions, or the solver's working files;
  - its only network access is its own model host;
  - it writes /work/result.json with a value and a unit.
The comparison with the private expected values happens afterwards, outside any container, in plain code.

Queries file (private, e.g. gt/queries.json): a list of
  {"id": "...", "group": "...", "what_to_measure": "...", "expected": 0.75, "unit": "m", "error_bound": "5%"}
error_bound is "N%" (relative), "exact", or "abs:X" (absolute, in the expected unit). expected may be null: the
judge's value is then recorded but not scored.

Judge image (ALIGNMENT item 23): every judge of one run starts in one image, by default the solver's. For final
scoring, name one image with --image and pin its ID with --image-id; scores.json records the image and its ID, and
one label folder never mixes answers made in different images.
"""
import hashlib
import json
import math
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .backends import sha256_file
from .trial import DISK_STOPS, ROOT, Trial

# unit -> (kind, factor to the base unit)
UNITS = {
    "m": ("length", 1.0), "meter": ("length", 1.0), "metre": ("length", 1.0), "meters": ("length", 1.0), "metres": ("length", 1.0),
    "cm": ("length", 0.01), "mm": ("length", 0.001), "in": ("length", 0.0254), "inch": ("length", 0.0254), "inches": ("length", 0.0254),
    "ft": ("length", 0.3048),
    "kg": ("mass", 1.0), "g": ("mass", 0.001), "lb": ("mass", 0.45359237),
    "m3": ("volume", 1.0), "m^3": ("volume", 1.0), "l": ("volume", 0.001), "liter": ("volume", 0.001), "litre": ("volume", 0.001),
    "ml": ("volume", 1e-6), "cm3": ("volume", 1e-6), "cm^3": ("volume", 1e-6),
    "deg": ("angle", 1.0), "degree": ("angle", 1.0), "degrees": ("angle", 1.0), "°": ("angle", 1.0), "rad": ("angle", 57.29577951308232),
    "count": ("count", 1.0), "": ("count", 1.0), "c": ("temperature", 1.0), "°c": ("temperature", 1.0),
    # The other units docs/data-format.md allows for gt_unit (image_frame queries, temperatures, ratios).
    "degc": ("temperature", 1.0), "px": ("pixel", 1.0), "pixel": ("pixel", 1.0), "pixels": ("pixel", 1.0),
    "percent": ("percent", 1.0), "%": ("percent", 1.0),
}
DEFAULT_LIMITS = {"wall_clock_s": 1200, "disk_mb": 4000, "memory_mb": 16000, "cpus": 4, "pids": 2048}


def _unit_key(unit):
    """The UNITS key of a unit as written ("cm", " PX ", None): one rule everywhere a unit is looked up."""
    return str(unit or "").strip().lower()


def convert(value, unit, counting=False):
    u = UNITS.get(_unit_key(unit))
    if u is None:
        if counting:                       # "2 objects", "8 chopsticks": any unknown word is a count of things
            return "count", float(value)
        raise ValueError(f"unknown unit {unit!r}")
    return u[0], float(value) * u[1]


def within(err, limit):
    """err <= limit, with an answer exactly on the bound counted as inside (1.1 against 1 at 10% is 0.10000000000000009)."""
    return err <= limit or math.isclose(err, limit, rel_tol=1e-9)


def compare(query, result):
    """Score one judge answer. Returns {"ok": bool|None, ...}; ok is None when there is nothing to score against."""
    out = {"id": query["id"], "group": query.get("group"), "expected": query.get("expected"), "unit": query.get("unit"),
           "error_bound": query.get("error_bound", "10%"), "got": None, "got_unit": None, "status": None, "ok": False}
    if not isinstance(result, dict):
        out["why"] = "no readable result"
        return out
    out["status"], out["got"], out["got_unit"] = result.get("status"), result.get("value"), result.get("unit")
    if result.get("status") == "missing" or result.get("value") is None:
        out["why"] = "the judge reports the object is missing from the reconstruction"      # missing counts as wrong
        return out
    if isinstance(result["value"], bool) or not isinstance(result["value"], (int, float)):
        out["why"] = "value is not a number"
        return out
    if not math.isfinite(result["value"]) or result.get("status") not in ("ok", "approximate", "ambiguous", "invalid"):
        # Not one of the answers the judge prompt allows: a failed evaluation, not a wrong reconstruction.
        out.update(malformed=True, why=f"not a valid judge answer (status {result.get('status')!r}, value {result['value']!r})")
        return out
    if result["status"] == "invalid":
        out["why"] = "the judge reports that the submission cannot be loaded"
        return out
    if query.get("expected") is None:
        out.update(ok=None, why="no expected value yet; recorded only")
        return out
    try:
        kind_e, exp = convert(query["expected"], query.get("unit"))
        kind_g, got = convert(result["value"], result.get("unit"), counting=kind_e == "count")
    except ValueError as e:
        out["why"] = str(e)
        return out
    if kind_e != kind_g:
        out["why"] = f"unit kind mismatch: expected {kind_e}, got {kind_g}"
        return out
    bound = str(out["error_bound"]).strip().lower()
    if bound == "exact":
        ok = abs(got - exp) < 1e-6
    elif bound.startswith("abs:"):
        ok = within(abs(got - exp), float(bound[4:]) * UNITS[_unit_key(query.get("unit"))][1])
    else:
        ok = within(abs(got - exp), abs(exp) * float(bound.rstrip("%")) / 100)
    out.update(ok=bool(ok), got_in_expected_unit=round(got / UNITS[_unit_key(query.get("unit"))][1], 6))
    return out


def norm_id(s):
    """An image ID as 64 lowercase hex characters ("sha256:" dropped), or None if it is not a full ID
    ("unknown", "unpacked-unknown", a short prefix, None)."""
    s = str(s or "").strip().lower()
    s = s[7:] if s.startswith("sha256:") else s
    return s if re.fullmatch(r"[0-9a-f]{64}", s) else None


def same_id(a, b):
    """True only for two known, equal IDs: an unknown ID never matches anything, itself included."""
    return norm_id(a) is not None and norm_id(a) == norm_id(b)


def judge_image(backend, backend_name, image, pin=None):
    """Return (image to start the judges with, its ID). With a pin, refuse unless the ID is exactly the pin.

    - Apptainer: with a pin the .sif is hashed now; the cached <sif>.sha256 could be stale (a file replaced with
      `cp -p` keeps an old mtime) and is rewritten when it is. An unpacked sandbox folder cannot be pinned.
    - Docker: the judges start from the image ID itself, so a tag moved after this check changes nothing.
    """
    docker = backend_name == "docker"
    if pin:
        want = norm_id(pin)
        if want is None:
            raise RuntimeError(f"--image-id must be a full image ID (64 hex characters, 'sha256:' optional), not {pin!r}")
        if docker:
            got = backend.image_digest(image)
        else:
            p = Path(image)
            if not p.is_file():
                raise RuntimeError(f"a pinned judge image must be a .sif file; {image} is not one")
            got = sha256_file(p)
            side = Path(str(p) + ".sha256")
            try:
                if not side.exists() or side.read_text().strip() != got:
                    side.write_text(got + "\n")
            except OSError:
                pass
        if norm_id(got) != want:
            raise RuntimeError(f"judge image {image} has ID {got}, not the pinned {pin}: refusing to judge")
    else:
        got = backend.image_digest(image)
        if norm_id(got) is None:
            # Without a readable ID no answer could be matched to its image: refuse now rather than score nothing.
            raise RuntimeError(f"cannot read the ID of judge image {image} (got {got!r}): use a .sif file, or put its .sha256 next to "
                               f"the unpacked folder" + (", and check that Docker has this image" if docker else ""))
    return (got if docker else image), got


def summarise(rows):
    """Three levels: single measurements, groups (all of a group's measurements correct), the whole scene."""
    scored = [r for r in rows if r["ok"] is not None and not r.get("pending")]
    groups = {}
    for r in rows:
        if r.get("group") is not None and r["ok"] is not None:
            groups.setdefault(r["group"], []).append(r)
    group_pass = {g: (None if any(x.get("pending") for x in rs) else all(x["ok"] for x in rs)) for g, rs in groups.items()}
    pending = [r["id"] for r in rows if r.get("pending")]
    return {"measurements_scored": len(scored), "measurements_correct": sum(1 for r in scored if r["ok"]),
            "accuracy": round(sum(1 for r in scored if r["ok"]) / len(scored), 4) if scored else None,
            "groups": group_pass, "groups_passed": sum(1 for v in group_pass.values() if v),
            "scene_pass": (None if pending else all(r["ok"] for r in scored)) if scored else None, "pending": pending}


SCENE_EXTS = (".blend", ".usd", ".usda", ".usdc", ".usdz", ".glb", ".gltf")


def nothing_to_measure(trial_dir, sub_root, scene_task=True):
    """Why the agent's output cannot be measured at all, or None. Empty output (any task) or, for a scene task, no
    scene file is the agent's outcome (scored 0). Output that was never collected is ours: refused, so it stays
    unscored until collected."""
    trial_dir, sub_root = Path(trial_dir), Path(sub_root)
    if not sub_root.is_dir():
        if (trial_dir / "artifacts.manifest.json").exists():          # collection ran and found nothing
            return "output/ is empty"
        raise RuntimeError("the trial has no collected output to judge (artifacts/output is missing)")
    files = [p for p in sub_root.rglob("*") if p.is_file() and not p.is_symlink()]
    if not files:
        return "output/ is empty"
    if not scene_task:
        return None
    try:
        named = json.loads((sub_root / "manifest.json").read_text()).get("scene_file")
    except (OSError, ValueError, AttributeError):
        named = None
    if isinstance(named, str) and named and (sub_root / named).is_file():
        return None
    if any(p.suffix.lower() in SCENE_EXTS for p in files):
        return None                                                   # a scene exists; the judge decides what it shows
    return f"no scene file (manifest scene_file {named!r}; none of {', '.join(SCENE_EXTS)} in output/)"


def run_judges(trial_dir, agent, agent_cfg, parallel=2, only=None, label=None, force=False, quiet=True, image=None, image_id=None):
    parent = Trial(trial_dir)
    jcfg = parent.task.get("judge")
    if not jcfg:
        raise RuntimeError("this task has no judge section in task.json")
    sub_root = parent.dir / "artifacts" / "output"
    template = (parent.task_dir / jcfg["prompt"]).read_text()
    queries = json.loads((parent.task_dir / jcfg["queries"]).read_text())
    if only:
        queries = [q for q in queries if q["id"] in only]
    label = label or f"{agent}-{agent_cfg.get('model') or 'default'}".replace("/", "_")
    jroot = parent.dir / "judge"
    limits = {**DEFAULT_LIMITS, **jcfg.get("limits", {})}
    backend_name = parent.cfg.get("backend", "apptainer")
    image = image or parent.cfg["image"]
    run_image, image_digest = judge_image(parent.backend, backend_name, image, image_id)
    # What an answer depends on besides the image: the question as asked, the submission's files and the judge.
    man = parent.dir / "artifacts.manifest.json"
    sub_id = hashlib.sha256(json.dumps(json.loads(man.read_text())["files"], sort_keys=True).encode()).hexdigest() if man.is_file() else None

    def judged_what(q):
        return {"question": hashlib.sha256(template.replace("{WHAT_TO_MEASURE}", q["what_to_measure"]).encode()).hexdigest(),
                "submission": sub_id, "agent": agent, "model": agent_cfg.get("model"), "effort": agent_cfg.get("effort")}

    if not force:
        # One label folder, one image: answers kept from an earlier run must come from this same image.
        clash = []
        for q in queries:
            sub = jroot / label / q["id"]
            try:
                if (sub / "result.json").exists():
                    had = (json.loads((sub / "result.json").read_text()).get("pins") or {}).get("image")
                    if not same_id(had, image_digest):
                        clash.append(f"{q['id']} (made with {had})")
                    key = jroot / label / f"{q['id']}.judged.json"          # absent for answers made before this record existed
                    if key.is_file():
                        was, now_ = json.loads(key.read_text()), judged_what(q)
                        diff = [k for k in now_ if was.get(k) != now_[k]]
                        if diff:
                            clash.append(f"{q['id']} (the {', '.join(diff)} changed since)")
                elif sub.exists() and json.loads((sub / "trial.json").read_text()).get("image") != run_image:
                    clash.append(f"{q['id']} (unfinished, started with {json.loads((sub / 'trial.json').read_text()).get('image')})")
            except (OSError, ValueError):
                clash.append(f"{q['id']} (unreadable record)")
        if clash:
            raise RuntimeError(f"{jroot / label} holds answers that do not belong to this judge run: {'; '.join(clash)}. "
                               f"This run's image is {image}, ID {image_digest}. Judge again with --force (or remove those folders), "
                               f"or use a new --label.")

    def one(q):
        sub = jroot / label / q["id"]
        if force and sub.exists():
            import shutil
            shutil.rmtree(sub)
        if not (sub / "result.json").exists():
            if sub.exists():                                   # an interrupted judge run: continue it
                cmd = [sys.executable, "-m", "r2s", "resume", str(sub)]
            else:
                (jroot / label).mkdir(parents=True, exist_ok=True)
                (jroot / label / f"{q['id']}.judged.json").write_text(json.dumps(judged_what(q), indent=1))
                tdir = jroot / "_tasks" / label / q["id"]
                (tdir / "input").mkdir(parents=True, exist_ok=True)
                (tdir / "instruction.md").write_text(template.replace("{WHAT_TO_MEASURE}", q["what_to_measure"]))
                (tdir / "input" / "question.txt").write_text(q["what_to_measure"] + "\n")
                (tdir / "task.json").write_text(json.dumps({
                    "id": f"{parent.task['id']}:judge:{q['id']}", "instruction": "instruction.md", "input_dir": "input",
                    "outputs": ["result.json"], "gpu": bool(jcfg.get("gpu", False)),
                    "network": jcfg.get("network", {"profile": "model"}), "limits": limits}, indent=1))
                cfg = dict(agent_cfg)
                cfg["extra_mounts"] = list(cfg.get("extra_mounts", [])) + [[str(sub_root), "/work/submission", True]]
                cmd = [sys.executable, "-m", "r2s", "run", "--task", str(tdir), "--agent", agent, "--model", agent_cfg.get("model", ""),
                       "--effort", agent_cfg.get("effort") or "high", "--auth", agent_cfg.get("auth", "subscription"),
                       "--agent-cfg", json.dumps(cfg), "--jobs", str(jroot), "--job", label, "--trial", q["id"],
                       "--image", run_image, "--backend", backend_name,
                       "--gpu", "auto" if jcfg.get("gpu") else ""] + (["--quiet"] if quiet else [])
            proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
            start_error = (proc.stderr or "").strip().splitlines()[-1][:300] if proc.returncode not in (0, 3) and proc.stderr else None
        else:
            start_error = None
        row, result = None, None
        try:
            row = json.loads((sub / "result.json").read_text())
        except (OSError, ValueError):
            pass
        ans = sub / "artifacts" / "result.json"
        where = "result.json"
        if not ans.is_file():
            # Judges sometimes put their files in a subfolder. Accept it when there is exactly one candidate.
            found = [p for p in (sub / "work").rglob("result.json")
                     if p.is_file() and not p.is_symlink() and "submission" not in p.relative_to(sub / "work").parts
                     and p.stat().st_size < 1 << 20] if (sub / "work").is_dir() else []
            if len(found) == 1:
                ans, where = found[0], str(found[0].relative_to(sub / "work"))
        if ans.is_file() and not ans.is_symlink():
            try:
                result = json.loads(ans.read_text())
            except ValueError:
                result = None
        c = compare(q, result)
        c["result_file"] = where if result is not None else None
        # No answer is a failed evaluation, not a wrong reconstruction: pending, to be judged again.
        if result is None:
            c.update(ok=None if q.get("expected") is None else False, pending=True,
                     why=f"judge did not finish: {(row and row.get('exit_reason')) or start_error or 'no record'}")
        elif c.pop("malformed", False):
            c.update(ok=None if q.get("expected") is None else False, pending=True)
        used = ((row or {}).get("pins") or {}).get("image")
        c["judge"] = {"exit_reason": row and row.get("exit_reason"), "active_s": row and row.get("active_s"),
                      "usage": row and row.get("usage"), "method": (result or {}).get("method"), "notes": (result or {}).get("notes"),
                      "entities": (result or {}).get("entities"), "image_id": used}
        if result is not None and not same_id(used, image_digest):
            # The image changed under this run (or its ID is unknown): the answer does not count for this image.
            c.update(ok=None if q.get("expected") is None else False, pending=True,
                     why=f"judged in image {used}, not this run's {image_digest}")
        return c

    try:
        solver_image_id = (json.loads((parent.dir / "result.json").read_text()).get("pins") or {}).get("image")
    except (OSError, ValueError):
        solver_image_id = None
    t0 = time.time()
    v = parent.task.get("verifier") or {}
    scene_task = bool(v.get("dir")) and (parent.task_dir / v["dir"] / "check_output.py").is_file()   # r2s prepare's 3D tasks
    stopped = parent.status.get("exit_reason")
    nothing = None if stopped in DISK_STOPS else nothing_to_measure(parent.dir, sub_root, scene_task)
    if stopped in DISK_STOPS:
        # We stopped the solver for disk: that is never held against the model (Bryan, 2026-12-15), so nothing is
        # judged or scored until the run is resumed (`r2s resume --disk-mb N`) and finishes.
        rows = []
        for q in queries:
            c = compare(q, {"status": "missing", "value": None})
            c.update(ok=None if q.get("expected") is None else False, pending=True, result_file=None, judge=None,
                     why=f"the solver run was stopped for disk ({stopped}), not by the model: resume it, then judge")
            rows.append(c)
    elif nothing:
        # The agent delivered nothing a judge could measure: every question is wrong (0), as BenchCAD scores a part
        # with no solid. No judge is started. Bryan, 2026-12-15: no format gate; only an unmeasurable output is 0.
        rows = []
        for q in queries:
            c = compare(q, {"status": "missing", "value": None})
            c.update(why=f"nothing to measure: {nothing}", result_file=None, judge=None)
            rows.append(c)
    else:
        with ThreadPoolExecutor(max(1, parallel)) as ex:
            rows = list(ex.map(one, queries))
    if image_id and backend_name != "docker":
        # A pinned .sif replaced during the run while keeping an old mtime would fool the cached hash each judge
        # records: hash it again now, and count nothing if it is no longer the pinned image.
        after = sha256_file(Path(image)) if Path(image).is_file() else None
        if not same_id(after, image_digest):
            for c in rows:
                if not c.get("pending"):
                    c.update(ok=None if c.get("expected") is None else False, pending=True,
                             why=f"the judge image changed during the run (now {after}, pinned {image_digest})")
    scores_p = jroot / label / "scores.json"
    if only and scores_p.is_file():             # --only judges some questions again: keep the other rows
        old = {r["id"]: r for r in json.loads(scores_p.read_text()).get("measurements", [])}
        old.update({r["id"]: r for r in rows})
        order = [q["id"] for q in json.loads((parent.task_dir / jcfg["queries"]).read_text())]
        rows = [old[i] for i in order if i in old]
    out = {"trial": parent.name, "task": parent.task["id"], "judge": {"agent": agent, "model": agent_cfg.get("model"),
           "effort": agent_cfg.get("effort"), "auth": agent_cfg.get("auth", "subscription"), "image": image, "image_id": image_digest,
           "image_pinned": bool(image_id), "solver_image_id": solver_image_id},
           "seconds": round(time.time() - t0),
           "summary": summarise(rows), "measurements": rows}
    (jroot / label).mkdir(parents=True, exist_ok=True)
    (jroot / label / "scores.json").write_text(json.dumps(out, indent=1, default=str))
    return out
