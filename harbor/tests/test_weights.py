"""Unit tests for the model-weight check on Harbor trials: our Apptainer back end reads what the container wrote before it is
deleted, and to_r2s_trial.py checks trials other people send. No container is started, no model is called.

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_weights.py
"""
import json
import logging
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent / "sandbox"))
from r2s_harbor.env import ApptainerEnvironment  # noqa: E402
import to_r2s_trial as bridge  # noqa: E402

results = []


def case(fn):
    try:
        fn()
        results.append((fn.__name__, True, ""))
    except Exception as e:                          # an assertion or any crash is a failure
        results.append((fn.__name__, False, f"{type(e).__name__}: {e}"))
    return fn


def _env(trial, scratch):
    """The parts of an environment _weight_check uses."""
    logs = Path(trial) / "env-main"
    logs.mkdir(parents=True, exist_ok=True)
    return types.SimpleNamespace(_scratch=Path(scratch), _image=None, _log_dir=lambda: logs, logger=logging.getLogger("test"),
                                 trial_paths=types.SimpleNamespace(trial_dir=str(trial)))


def _write(p, mb):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * (mb << 20))


@case
def what_the_container_wrote_is_checked_before_it_is_deleted():
    for inside in (True, False):                    # the writable layer in the trial's folder (default) or under scratch_root
        with tempfile.TemporaryDirectory() as d:
            trial = Path(d) / "trial"
            scratch = trial / "scratch-main" if inside else Path(d) / "elsewhere"
            e = _env(trial, scratch)
            _write(scratch / "ovl" / "upper" / "root" / "model.safetensors", 6)
            _write(scratch / "ovl" / "upper" / "work" / "sparse" / "images.bin", 6)
            (trial / "env-main" / "egress.jsonl").write_text(json.dumps({"verdict": "deny", "host": "huggingface.co"}) + "\n")
            ApptainerEnvironment._weight_check(e)
            r = json.loads((trial / "env-main" / "weights.json").read_text())
            assert [f["file"] for f in r["weight_files"]] == ["ovl/upper/root/model.safetensors"], (inside, r)
            assert r["refused_model_hosts"] == {"huggingface.co": 1}, r


@case
def nothing_to_check_writes_nothing():
    with tempfile.TemporaryDirectory() as d:
        e = _env(Path(d) / "trial", Path(d) / "gone")
        ApptainerEnvironment._weight_check(e)
        assert not (Path(d) / "trial" / "env-main" / "weights.json").exists()


@case
def a_trial_from_outside_is_checked_when_it_is_converted():
    with tempfile.TemporaryDirectory() as d:
        task = Path(d) / "task"
        (task / "gt").mkdir(parents=True)
        (task / "gt" / "queries.json").write_text("[]")
        (task / "task.json").write_text(json.dumps({"id": "mini", "instruction": "i.md", "limits": {}, "judge": {"prompt": "p.md", "queries": "gt/queries.json"}}))
        h = Path(d) / "h"
        _write(h / "artifacts" / "work" / "output" / "depth.pth", 6)
        (h / "result.json").write_text("{}")
        img = Path(d) / "img.sif"
        img.write_bytes(b"not an image")
        out = bridge.convert(h, task, Path(d) / "out", image=str(img))
        assert out["weights"]["flagged"] is True and out["weights"]["files"] == 1, out
        assert json.loads((Path(d) / "out" / "weights.json").read_text())["weight_files"][0]["file"] == "artifacts/work/output/depth.pth"


for name, good, why in results:
    print(("PASS " if good else "FAIL ") + name + ("" if good else f"   [{why}]"))
print(f"{sum(g for _, g, _ in results)} of {len(results)} tests passed")
sys.exit(0 if all(g for _, g, _ in results) else 1)
