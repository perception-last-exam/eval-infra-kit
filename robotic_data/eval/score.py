"""Scores a submission: runs its scene in the simulator, measures it and writes report.json and report.md.

    python score.py <output folder or scene file> [--engine mujoco|isaac] [--out <report folder>]
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from engines.snapshot import Snapshot
from metrics import evaluate

HERE = Path(__file__).resolve().parent
GROUND_TRUTH = HERE.parent / "data" / "groundtruth"
SCENES = {"mujoco": ("scene.xml",), "isaac": ("scene.usda", "scene.usd", "scene.usdc")}
TIMEOUT_S = 1800


def find_scene(path, engine):
    if path.is_file():
        return next(e for e, names in SCENES.items() if path.suffix in {Path(n).suffix for n in names}), path
    for e, names in SCENES.items():
        for n in names:
            if engine in (None, e) and (path / n).is_file():
                return e, path / n
    raise SystemExit(f"no scene file in {path}")


def simulate(engine, scene, out):
    """In a process of its own: a submission can crash the simulator, and Isaac Sim wants a fresh one."""
    snapshot = (out / "snapshot.pkl").resolve()
    snapshot.unlink(missing_ok=True)
    with open(out / "simulator.log", "w") as log:
        try:
            subprocess.run([sys.executable, "-m", f"engines.{engine}_engine", scene.resolve(), snapshot], cwd=HERE, stdout=log, stderr=log, timeout=TIMEOUT_S,
                           env={**os.environ, "OMNI_KIT_ACCEPT_EULA": "YES"})
        except subprocess.TimeoutExpired:
            return Snapshot(engine, error=f"the simulation took more than {TIMEOUT_S} s")
    return Snapshot.load(snapshot) if snapshot.exists() else Snapshot(engine, error="the simulator crashed, see simulator.log")


def markdown(report):
    lines = [f"# Score {report['score']:.2f} ({report['engine']})", "", *([f"**{report['error']}**", ""] if report["error"] else []),
             "| Group | Share correct |", "|---|---|", *(f"| {g} | {s:.2f} |" for g, s in report["groups"].items()), "",
             "| Question | Truth | Measured | Error | |", "|---|---|---|---|---|"]
    for q in report["questions"]:
        verdict = "correct" if q["correct"] else "wrong"
        error = "" if q["error"] is None else f"{q['error']:.1%}"
        lines.append(f"| {q['id'].rsplit('-', 1)[1]}: {q['question']} | {q['truth']:g} {q['unit']} | {'missing' if q['measured'] is None else format(q['measured'], 'g')} | {error} | {verdict} |")
    lines += ["", "| Physics | Share |", "|---|---|", *(f"| {k} | {v:.2f} |" for k, v in report["physics"].items())]
    return "\n".join(lines) + "\n"


def score(path, engine=None, out=None):
    engine, scene = find_scene(Path(path), engine)
    out = Path(out or scene.parent / f"report_{engine}")
    out.mkdir(parents=True, exist_ok=True)
    truth = json.loads((GROUND_TRUTH / "layout.json").read_text()) | json.loads((GROUND_TRUTH / "scene.json").read_text())
    report = evaluate(simulate(engine, scene, out), truth)
    (out / "report.json").write_text(json.dumps(report, indent=1))
    (out / "report.md").write_text(markdown(report))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path")
    parser.add_argument("--engine", choices=SCENES)
    parser.add_argument("--out")
    args = parser.parse_args()
    result = score(args.path, args.engine, args.out)
    print(json.dumps({k: result[k] for k in ("engine", "error", "score", "groups", "physics")}, indent=1))
