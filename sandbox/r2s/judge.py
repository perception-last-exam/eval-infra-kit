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
"""
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .trial import ROOT, Trial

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
        ok = round(got) == round(exp) and abs(got - round(got)) < 1e-6
    elif bound.startswith("abs:"):
        ok = abs(got - exp) <= float(bound[4:]) * UNITS[_unit_key(query.get("unit"))][1]
    else:
        ok = exp != 0 and abs(got - exp) / abs(exp) <= float(bound.rstrip("%")) / 100
    out.update(ok=bool(ok), got_in_expected_unit=round(got / UNITS[_unit_key(query.get("unit"))][1], 6))
    return out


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


def run_judges(trial_dir, agent, agent_cfg, parallel=2, only=None, label=None, force=False, quiet=True):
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

    def one(q):
        sub = jroot / label / q["id"]
        if force and sub.exists():
            import shutil
            shutil.rmtree(sub)
        if not (sub / "result.json").exists():
            if sub.exists():                                   # an interrupted judge run: continue it
                cmd = [sys.executable, "-m", "r2s", "resume", str(sub)]
            else:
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
                       "--effort", agent_cfg.get("effort", "medium"), "--auth", agent_cfg.get("auth", "subscription"),
                       "--agent-cfg", json.dumps(cfg), "--jobs", str(jroot), "--job", label, "--trial", q["id"],
                       "--image", parent.cfg["image"], "--backend", parent.cfg.get("backend", "apptainer"),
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
        c["judge"] = {"exit_reason": row and row.get("exit_reason"), "active_s": row and row.get("active_s"),
                      "usage": row and row.get("usage"), "method": (result or {}).get("method"), "notes": (result or {}).get("notes"),
                      "entities": (result or {}).get("entities")}
        return c

    t0 = time.time()
    if not sub_root.is_dir():
        raise RuntimeError("the trial has no collected output to judge (artifacts/output is missing)")
    with ThreadPoolExecutor(max(1, parallel)) as ex:
        rows = list(ex.map(one, queries))
    out = {"trial": parent.name, "task": parent.task["id"], "judge": {"agent": agent, "model": agent_cfg.get("model"),
           "effort": agent_cfg.get("effort"), "auth": agent_cfg.get("auth", "subscription")}, "seconds": round(time.time() - t0),
           "summary": summarise(rows), "measurements": rows}
    (jroot / label).mkdir(parents=True, exist_ok=True)
    (jroot / label / "scores.json").write_text(json.dumps(out, indent=1, default=str))
    return out
