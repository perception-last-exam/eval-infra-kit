#!/usr/bin/env python3
"""Tests for runs/protocol.py and summarize.py's scoring path. Run: python3 runs/tests/test_protocol.py"""
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

RUNS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNS))
import protocol as P  # noqa: E402


def approx(a, b):
    return a is not None and math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)


def test_units():
    assert approx(P.convert(41.7, "cm", "m"), 0.417)
    assert approx(P.convert(250, "milliliters", "L"), 0.25)
    assert approx(P.convert(250, "mL", "cm³"), 250)
    assert approx(P.convert(1.2, "kilograms", "g"), 1200)
    assert approx(P.convert(30, "degrees", "deg"), 30)
    assert approx(P.convert(30, "°", "deg"), 30)
    assert approx(P.convert(12, "pixels", "px"), 12)
    assert approx(P.convert(3, "count", "count"), 3)
    assert approx(P.convert(3, "objects", "count"), 3)
    assert approx(P.convert(21, "°C", "degC"), 21)
    assert approx(P.convert(21, "degrees Celsius", "degC"), 21)
    assert approx(P.convert(5, "cm^3", "mL"), 5)
    assert P.convert(1, "cm", "kg") is None
    assert P.convert(1, "furlong", "m") is None
    assert P.convert(1, None, "m") is None
    assert approx(P.convert(500, "ms", "s"), 0.5)                     # not "m" with a plural s
    assert approx(P.convert(2, "cm²", "mm2"), 200)
    assert approx(P.convert(1.0, "g/cm3", "kg/m3"), 1000)
    assert approx(P.convert(0.5, "ratio", "ratio"), 0.5)


def test_readings():
    assert P.reading(None, "m")["state"] == "pending"
    assert P.reading({"value": None, "status": "missing"}, "m")["state"] == "model_wrong"
    assert P.reading({"value": None, "status": "invalid"}, "m")["state"] == "model_wrong"
    assert P.reading({"value": 1, "unit": "m", "status": "weird"}, "m")["state"] == "pending"
    assert P.reading({"value": 1, "unit": "m"}, "m")["state"] == "pending"          # no status
    assert P.reading({"value": "1.2", "unit": "m", "status": "ok"}, "m")["state"] == "pending"
    assert P.reading({"value": True, "unit": "m", "status": "ok"}, "m")["state"] == "pending"
    assert P.reading({"value": 1.0, "status": "ok"}, "m")["state"] == "pending"     # no unit is not assumed
    r = P.reading({"value": 3, "status": "ok"}, "count")                             # counts may omit the unit
    assert r["state"] == "scored" and r["value_in_gt_unit"] == 3
    r = P.reading({"value": 41.7, "unit": "cm", "status": "Ambiguous"}, "m")
    assert r["state"] == "scored" and approx(r["value_in_gt_unit"], 0.417)


def test_decide():
    ok = {"value": 0.43, "unit": "m", "status": "ok"}
    rd = lambda d: P.reading(d, "m")
    v = P.decide([rd(ok)], 0.40, "m")
    assert v["state"] == "decided" and v["correct"] and approx(v["error"], 0.075)
    v = P.decide([rd({**ok, "value": 0.45})], 0.40, "m")
    assert v["state"] == "decided" and not v["correct"]
    # exactly 10 % counts as correct
    assert P.decide([rd({**ok, "value": 0.44})], 0.40, "m")["correct"]
    # infra failure is pending, never wrong
    v = P.decide([rd(None)], 0.40, "m")
    assert v["state"] == "pending"
    assert P.release_bar([v]) is None
    # model_wrong is decided and wrong
    v = P.decide([rd({"value": None, "status": "missing"})], 0.40, "m")
    assert v["state"] == "decided" and not v["correct"] and v["error"] is None
    json.dumps(v, allow_nan=False)
    # median of three; one outlier does not flip it, but the spread is flagged
    v = P.decide([rd(ok), rd({**ok, "value": 0.41}), rd({**ok, "value": 0.90})], 0.40, "m", min_judges=3)
    assert v["correct"] and v["judges_disagree"] and approx(v["median_value"], 0.43)
    # the score is the error of the median value, so value and verdict agree
    v = P.decide([rd({**ok, "value": 0.30}), rd({**ok, "value": 0.40}), rd({**ok, "value": 0.50})], 0.40, "m")
    assert v["correct"] and approx(v["median_value"], 0.40) and approx(v["error"], 0.0), v
    # half or more missing -> wrong
    v = P.decide([rd(ok), rd({"value": None, "status": "missing"})], 0.40, "m")
    assert not v["correct"] and v["error"] is None
    # a count with an empty unit string
    assert P.reading({"value": 3, "unit": "", "status": "ok"}, "count")["state"] == "scored"
    v = P.decide([rd(ok), rd({**ok, "value": 0.431})], 0.40, "m")
    assert not v["judges_disagree"]
    # too few usable judges -> pending
    v = P.decide([rd(ok), rd(None), rd(None)], 0.40, "m", min_judges=3)
    assert v["state"] == "pending"
    # mixed found / missing is flagged
    v = P.decide([rd(ok), rd(ok), rd({"value": None, "status": "missing"})], 0.40, "m")
    assert v["correct"] and v["judges_disagree"]
    # GT 0 needs an absolute tolerance
    assert P.decide([rd(ok)], 0, "m")["state"] == "pending"
    v = P.decide([P.reading({"value": 0.004, "unit": "m", "status": "ok"}, "m")], 0, "m", abs_tol=0.005)
    assert v["state"] == "decided" and v["correct"] and v["error_kind"] == "absolute"
    # missing gt
    assert P.decide([rd(ok)], None, "m")["state"] == "pending"


def test_release_bar():
    wrong = {"state": "decided", "correct": False, "n_decided": 3}
    right = {"state": "decided", "correct": True, "n_decided": 3}
    assert P.release_bar([wrong, wrong]) is True
    assert P.release_bar([wrong, right]) is False
    assert P.release_bar([wrong, {"state": "pending"}]) is None
    assert P.release_bar([wrong, {**wrong, "n_decided": 1}]) is None   # one judge cannot retire a query
    assert P.release_bar([]) is None


def test_isolation():
    with tempfile.TemporaryDirectory() as td:
        os.environ["R2S_SCRATCH"] = str(Path(td) / "scratch")
        sub = Path(td) / "out"
        (sub / "src").mkdir(parents=True)
        (sub / "manifest.json").write_text("{}")
        som = Path(td) / "q.som.png"
        som.write_bytes(b"png")
        w = P.judge_workdir(sub, som)
        w2 = P.fresh_workdir("other")
        assert w.parent == Path(td) / "scratch" / "r2s-sessions" and oct((w.parent.stat().st_mode) & 0o777) == "0o300"
        assert w.name.startswith("s-") and "judge" not in w.name
        assert sorted(p.name for p in w.iterdir()) == ["som.png", "submission"]
        try:
            (w / "submission" / "x").write_text("no")
            raise AssertionError("submission/ should be read-only")
        except PermissionError:
            pass
        (w / "result.json").write_text('{"value": 1}')
        (w / "views").mkdir()
        (w / "views" / "check.png").write_bytes(b"png")
        (w / ".venv" / "lib").mkdir(parents=True)
        (w / ".venv" / "lib" / "big.so").write_bytes(b"x")
        P.collect(w, Path(td) / "judge" / "k1")
        k1 = Path(td) / "judge" / "k1"
        assert (k1 / "result.json").exists() and (k1 / "views" / "check.png").exists() and not w.exists()
        assert not (k1 / "submission").exists() and not (k1 / ".venv").exists()
        del os.environ["R2S_SCRATCH"]


def test_compose_what():
    sys.path.insert(0, str(RUNS.parent / "prompts" / "round2"))
    import prompts
    t = prompts.compose_what({"definition": "pixel distance in frame 12", "frame_index": 1, "gt_unit": "px"})
    assert "Measure it in frame 1 of the video" in t, t
    t = prompts.compose_what({"definition": "pixel distance in frame 12", "frame_index": 12, "gt_unit": "px"})
    assert "Measure it in frame" not in t, t


def test_summarize_end_to_end():
    """A fake runs folder: one round-1 run (single judge) and one agent-variant run (k1..k3)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        ex, runs = td / "examples", td / "runs"
        sj = ex / "someone" / "scene-a" / "scene.json"
        sj.parent.mkdir(parents=True)
        sj.write_text(json.dumps({"queries": [
            {"query_id": "scene-a-q1", "kind": "distance", "gt_value": 0.40, "gt_unit": "m"},
            {"query_id": "scene-a-q2", "kind": "count", "gt_value": 3, "gt_unit": "count"},
            {"query_id": "scene-a-q3", "kind": "angle", "gt_value": 90, "gt_unit": "deg"}]}))

        def res(path, value, unit, status="ok"):
            path.mkdir(parents=True, exist_ok=True)
            (path / "result.json").write_text(json.dumps({"value": value, "unit": unit, "status": status}))
        r1 = runs / "scene-a" / "blender"
        (r1 / "solver").mkdir(parents=True)
        (r1 / "logs").mkdir()
        res(r1 / "judge" / "scene-a-q1", 41, "cm")
        res(r1 / "judge" / "scene-a-q3", 91, "degrees")
        r2 = runs / "scene-a" / "claude-openusd"
        (r2 / "solver").mkdir(parents=True)
        (r2 / "logs").mkdir()
        for k, v in ((1, 0.30), (2, 0.31), (3, 0.30)):
            res(r2 / "judge" / "scene-a-q1" / f"k{k}", v, "m")
        res(r2 / "judge" / "scene-a-q2" / "k1", 3, None)
        (r2 / "judge" / "scene-a-q2" / "k2").mkdir(parents=True)  # judge crashed: no result.json
        res(r2 / "judge" / "scene-a-q2" / "k3", 3, "count")
        res(r2 / "judge" / "scene-a-q3" / "k2", None, None, "missing")   # k1 never ran; k2 says missing
        env = dict(os.environ, R2S_RUNS=str(runs), R2S_EXAMPLES=str(ex), R2S_MIN_JUDGES="1")
        subprocess.run([sys.executable, str(RUNS / "summarize.py")], env=env, check=True, capture_output=True)
        rows = {r["run"]: r for r in json.loads((runs / "summary.json").read_text())}
        assert set(rows) == {"blender", "claude-openusd"}
        assert rows["claude-openusd"]["agent"] == "claude" and rows["blender"]["agent"] == "codex"
        j = {(x["query_id"], x["version"]): x for x in rows["blender"]["judges"]}
        assert j[("scene-a-q1", "lenient")]["correct10"] is True
        assert j[("scene-a-q3", "lenient")]["correct10"] is True           # "degrees" is understood
        assert j[("scene-a-q2", "lenient")]["state"] == "not_run"
        j = {(x["query_id"], x["version"]): x for x in rows["claude-openusd"]["judges"]}
        assert j[("scene-a-q1", "lenient")]["correct10"] is False and j[("scene-a-q1", "lenient")]["n_decided"] == 3
        q2 = j[("scene-a-q2", "lenient")]
        assert q2["correct10"] is True and q2["n_pending"] == 1, q2
        q3 = j[("scene-a-q3", "lenient")]
        assert q3["n_judges"] == 1 and q3["correct10"] is False and q3["rel_err"] is None, q3
        json.loads((runs / "summary.json").read_text(), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        bar = {(b["query_id"], b["version"]): b for b in json.loads((runs / "release_bar.json").read_text())}
        assert bar[("scene-a-q1", "lenient")]["all_wrong"] is None   # round-1 attempt used one judge
        assert bar[("scene-a-q2", "lenient")]["all_wrong"] is None   # decided on fewer than 3 judges


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("PASS ", name)
            except Exception as e:
                fails += 1
                print("FAIL ", name, repr(e))
    sys.exit(1 if fails else 0)
