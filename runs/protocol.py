"""Scoring and run-isolation rules shared by the round-2 drivers and summarize.py.

Scoring, per (run, query, judge version):
  1. Each judge run gives one reading: `scored` (a value converted to the GT unit), `model_wrong`
     (status missing/invalid: the reconstruction lacks the thing or cannot be loaded) or `pending`
     (no result.json, unreadable, unknown status, no number, no or unknown unit: the judge failed,
     not the model; run it again).
  2. A query is decided only when at least `min_judges` readings are not pending. If at least half of
     them are model_wrong, it is wrong. Otherwise the verdict is the error of the median scored value;
     `correct` = relative error <= tol.
  3. When the scored readings spread by more than SPREAD_FLAG of their median, the query is flagged
     `judges_disagree`: the wording is ambiguous and should be reworded (README, step 4).
  4. GT 0 has no relative error. Such a query is scored only with an absolute tolerance
     (`gt_abs_tol` in the query, in the GT unit); otherwise it is `pending` with reason "gt is 0".

A query meets the release bar only when every attempt of every model is decided and wrong
(`release_bar`): a pending reading never counts as a failure.
"""
import math
import os
import re
import shutil
import statistics
import tempfile
from pathlib import Path

TOL = 0.10
SPREAD_FLAG = 0.025
SCORED_STATUSES = {"ok", "approximate", "ambiguous"}
MODEL_WRONG_STATUSES = {"missing", "invalid"}

# canonical unit -> (dimension, factor to the dimension's base unit)
_UNITS = {
    "mm": ("length", 1e-3), "cm": ("length", 1e-2), "m": ("length", 1.0),
    "ml": ("volume", 1e-6), "l": ("volume", 1e-3), "cm3": ("volume", 1e-6), "m3": ("volume", 1.0),
    "g": ("mass", 1e-3), "kg": ("mass", 1.0),
    "px": ("pixel", 1.0), "deg": ("angle", 1.0), "rad": ("angle", 180 / math.pi),
    "degc": ("temperature", 1.0), "percent": ("percent", 1.0), "count": ("count", 1.0),
    "mm2": ("area", 1e-6), "cm2": ("area", 1e-4), "m2": ("area", 1.0), "px2": ("pixel_area", 1.0),
    "s": ("time", 1.0), "ms": ("time", 1e-3), "min": ("time", 60.0),
    "kg/m3": ("density", 1.0), "g/cm3": ("density", 1000.0), "g/ml": ("density", 1000.0),
    "ratio": ("ratio", 1.0), "n": ("force", 1.0),
}
_SYNONYMS = {
    "millimeter": "mm", "millimetre": "mm", "centimeter": "cm", "centimetre": "cm", "meter": "m", "metre": "m",
    "milliliter": "ml", "millilitre": "ml", "liter": "l", "litre": "l", "cc": "cm3", "cubic centimeter": "cm3",
    "cubic centimetre": "cm3", "cubic meter": "m3", "cubic metre": "m3",
    "gram": "g", "kilogram": "kg", "pixel": "px", "pix": "px",
    "degree": "deg", "°": "deg", "radian": "rad",
    "°c": "degc", "deg c": "degc", "degree c": "degc", "degree celsius": "degc", "celsius": "degc",
    "%": "percent", "pct": "percent",
    "item": "count", "object": "count", "piece": "count", "unit": "count", "#": "count",
    "square millimeter": "mm2", "square centimeter": "cm2", "square meter": "m2", "pixel area": "px2",
    "second": "s", "sec": "s", "millisecond": "ms", "minute": "min", "kg m-3": "kg/m3", "kg/m^3": "kg/m3",
    "newton": "n", "x": "ratio", "times": "ratio", "fraction": "ratio", "": "ratio",
}


def canon_unit(u):
    """Canonical unit name, or None when unknown. Plural forms, '^3', '³' and case are normalized."""
    if u is None:
        return None
    s = str(u).strip().lower().replace("³", "3").replace("²", "2").replace("^", "")
    s = re.sub(r"\s+", " ", s)
    if s in _UNITS:
        return s
    if s in _SYNONYMS:
        return _SYNONYMS[s]
    if s.endswith("s") and (s[:-1] in _SYNONYMS or s[:-1] in _UNITS):
        return _SYNONYMS.get(s[:-1], s[:-1])
    if s.startswith("degrees "):
        return canon_unit("degree " + s[8:])
    return None


def convert(value, unit_from, unit_to):
    """value in unit_from expressed in unit_to; None when either unit is unknown or the dimensions differ."""
    a, b = canon_unit(unit_from), canon_unit(unit_to)
    if not a or not b or _UNITS[a][0] != _UNITS[b][0]:
        return None
    return value * _UNITS[a][1] / _UNITS[b][1]


def _number(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


def reading(result, gt_unit):
    """One judge run's result.json (dict, or None if absent/unreadable) -> a reading dict."""
    if not isinstance(result, dict):
        return {"state": "pending", "why": "no readable result.json"}
    status = str(result.get("status") or "").strip().lower()
    if status in MODEL_WRONG_STATUSES:
        return {"state": "model_wrong", "status": status}
    if status not in SCORED_STATUSES:
        return {"state": "pending", "status": status, "why": f"status {status!r} is not one of the allowed values"}
    v = _number(result.get("value"))
    if v is None:
        return {"state": "pending", "status": status, "why": f"value {result.get('value')!r} is not a number"}
    unit = result.get("unit")
    if unit in (None, "") and canon_unit(gt_unit) in ("count", "ratio"):
        unit = gt_unit  # dimensionless: a bare number is unambiguous
    cv = convert(v, unit, gt_unit)
    if cv is None:
        return {"state": "pending", "status": status, "value": v, "unit": unit,
                "why": f"unit {unit!r} is missing, unknown or not comparable with {gt_unit!r}"}
    return {"state": "scored", "status": status, "value": v, "unit": unit, "value_in_gt_unit": cv}


def error_of(value, gt, abs_tol=None):
    """(error, correct) for one value; error is relative, or absolute over abs_tol when gt is 0."""
    if gt == 0:
        if abs_tol is None:
            return None, None
        e = abs(value)
        return e, e <= abs_tol
    e = abs(value - gt) / abs(gt)
    return e, e <= TOL + 1e-12


def decide(readings, gt, gt_unit=None, min_judges=1, abs_tol=None):
    """Aggregate the K readings of one (run, query, version) into a verdict dict."""
    gt = _number(gt)
    done = [r for r in readings if r["state"] != "pending"]
    out = {"n_judges": len(readings), "n_decided": len(done),
           "n_pending": len(readings) - len(done)}
    if gt is None:
        return {**out, "state": "pending", "why": "no numeric gt_value"}
    if gt == 0 and abs_tol is None:
        return {**out, "state": "pending", "why": "gt is 0: relative error undefined and the query gives no gt_abs_tol"}
    if len(done) < max(1, min_judges):
        return {**out, "state": "pending", "why": f"{len(done)} of {min_judges} judge runs gave a usable answer"}
    for r in done:
        if r["state"] == "scored":
            r["error"], _ = error_of(r["value_in_gt_unit"], gt, abs_tol)
    vals = sorted(r["value_in_gt_unit"] for r in done if r["state"] == "scored")
    kind = "absolute" if gt == 0 else "relative"
    if 2 * (len(done) - len(vals)) >= len(done):  # at least half say missing / invalid
        out.update(state="decided", error=None, correct=False, error_kind=kind)
    else:
        med = statistics.median(vals)
        err, ok = error_of(med, gt, abs_tol)
        out.update(state="decided", error=err, correct=bool(ok), error_kind=kind, median_value=med)
    if len(vals) >= 2:
        m = abs(statistics.median(vals)) or 1.0
        out["spread"] = (vals[-1] - vals[0]) / m
        out["judges_disagree"] = out["spread"] > SPREAD_FLAG
    if 0 < len(vals) < len(done):
        out["judges_disagree"] = True  # some judges found it, some reported it missing/invalid
    return out


RELEASE_MIN_JUDGES = 3


def release_bar(verdicts, min_judges=RELEASE_MIN_JUDGES):
    """True only if every attempt is decided by at least min_judges judge runs and wrong; None while any
    attempt is pending or rests on fewer judges (a single judge's error must not retire a query).
    It does not look at GT quality: callers keep only queries with real, checked GT."""
    if not verdicts or any(v.get("state") != "decided" or v.get("n_decided", 0) < min_judges for v in verdicts):
        return None
    return all(not v["correct"] for v in verdicts)


# ------------------------------------------------------------------ isolation
def scratch_root():
    """Where solver and judge sessions run (override with R2S_SCRATCH): outside the kit and the runs folder,
    and not under /tmp, which Codex's workspace-write sandbox lets every session write to. The root is
    mode 300 (enter and create, no read): a session can enter its own folder but cannot list the root, so it cannot find the other
    sessions (other judges' answers, the solver's video) by name. This keeps honest agents apart; it does
    not stop a determined one, which runs as the same user. Only the sandbox runner (sandbox/) does that."""
    root = Path(os.environ.get("R2S_SCRATCH") or Path.home() / ".cache") / "r2s-sessions"  # always our own subfolder
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o300)
    return root


def fresh_workdir(tag):
    """A new session folder with an unguessable name. tag only goes into the caller's logs, not the name."""
    return Path(tempfile.mkdtemp(prefix="s-", dir=scratch_root()))


def judge_workdir(submission, som=None):
    """A fresh folder holding only submission/ (a copy, read-only) and, for SoM queries, som.png."""
    w = fresh_workdir("judge")
    if submission and Path(submission).is_dir():
        shutil.copytree(submission, w / "submission", symlinks=True)
        for p in sorted((w / "submission").rglob("*"), reverse=True):
            if not p.is_symlink():
                p.chmod(0o555 if p.is_dir() else 0o444)
        (w / "submission").chmod(0o555)
    if som:
        shutil.copy(som, w / "som.png")
    return w


SKIP_DIRS = {"submission", "site-packages", "node_modules", "__pycache__", ".venv", "venv", ".measure_env"}


def collect(workdir, dest, max_mb=50):
    """Copy everything the judge wrote (result.json, measure.py, its check renders) to dest, without the
    submission copy, virtual environments or files over max_mb, then delete the session folder."""
    workdir, dest = Path(workdir), Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for p in sorted(workdir.rglob("*")):
        rel = p.relative_to(workdir)
        if any(part in SKIP_DIRS for part in rel.parts) or p.is_symlink() or not p.is_file():
            continue
        if p.stat().st_size > max_mb * 1e6:
            continue
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(p, dest / rel)
    sub = workdir / "submission"
    if sub.exists():
        for p in [sub, *sub.rglob("*")]:
            if not p.is_symlink():
                p.chmod(0o755 if p.is_dir() else 0o644)
    shutil.rmtree(workdir, ignore_errors=True)


def som_image(scene_json, query):
    """The query's set-of-mark image (field `som_image`, relative to scene.json), or None."""
    s = query.get("som_image")
    if not s:
        return None
    p = (Path(scene_json).parent / s).resolve()
    return p if p.is_file() else None
