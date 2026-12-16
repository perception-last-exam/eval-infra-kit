"""Unit tests for the disk rules of 2026-12-15 (Bryan: "We should be generous and not penalize agents for using much
space"): pip keeps no download cache in Docker trials, and a Harbor trial our back ends stopped for disk is marked by
to_r2s_trial.py so that `r2s judge` judges and scores nothing for it. No container is started, no model is called.

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_disk.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent / "sandbox"))
from r2s_harbor import docker_env as de  # noqa: E402
import to_r2s_trial as bridge  # noqa: E402

results = []


def case(fn):
    try:
        fn()
        results.append((fn.__name__, True, ""))
    except Exception as e:                          # an assertion or any crash is a failure
        results.append((fn.__name__, False, f"{type(e).__name__}: {e}"))
    return fn


@case
def compose_turns_pip_cache_off_whatever_form_the_environment_has():
    main = de.MAIN_SERVICE_NAME
    c = de.harden_compose({"services": {main: {}}}, 100, None)
    assert c["services"][main]["environment"] == {"PIP_NO_CACHE_DIR": "1"}, c
    c = de.harden_compose({"services": {main: {"environment": {"A": "1"}}}}, 100, None)
    assert c["services"][main]["environment"] == {"A": "1", "PIP_NO_CACHE_DIR": "1"}, c
    c = de.harden_compose({"services": {main: {"environment": ["A=1"]}}}, 100, None)
    assert c["services"][main]["environment"] == ["A=1", "PIP_NO_CACHE_DIR=1"], c
    c = de.harden_compose({"services": {main: {"environment": ["PIP_NO_CACHE_DIR=1"]}}}, 100, None)
    assert c["services"][main]["environment"] == ["PIP_NO_CACHE_DIR=1"], c
    assert issubclass(de.HostDiskLowError, RuntimeError) and de.SaferDockerOptions().host_free_mb == 3000


def _harbor_trial(d, exception_type=None, step_exception=None, note=None, output=True):
    h = Path(d) / "harbor-trial"
    h.mkdir()
    res = {"exception_info": {"exception_type": exception_type, "exception_message": "storage 2861 MB over the 2000 MB limit"}
           if exception_type else None, "verifier_result": {"rewards": {"ok": 1}},
           "step_results": [{"exception_info": {"exception_type": step_exception, "exception_message": "low"}}]
           if step_exception else []}
    (h / "result.json").write_text(json.dumps(res))
    if note:
        (h / "env-main").mkdir()
        (h / "env-main" / note).write_text("the disk that holds this trial has 900 MB free")
    if output:
        (h / "artifacts" / "work" / "output").mkdir(parents=True)
        (h / "artifacts" / "work" / "output" / "manifest.json").write_text("{}")
    return h


@case
def bridge_finds_every_disk_stop_and_nothing_else():
    with tempfile.TemporaryDirectory() as d:
        h = _harbor_trial(d, "StorageLimitExceededError")
        assert bridge.disk_stop(h, json.loads((h / "result.json").read_text()))[0] == "disk_limit"
    with tempfile.TemporaryDirectory() as d:
        h = _harbor_trial(d, step_exception="HostDiskLowError")
        assert bridge.disk_stop(h, json.loads((h / "result.json").read_text()))[0] == "host_disk_low"
    with tempfile.TemporaryDirectory() as d:
        h = _harbor_trial(d, note="host-disk-low.txt")
        assert bridge.disk_stop(h, json.loads((h / "result.json").read_text()))[0] == "host_disk_low"
    with tempfile.TemporaryDirectory() as d:
        h = _harbor_trial(d, "AgentTimeoutError")
        assert bridge.disk_stop(h, json.loads((h / "result.json").read_text())) is None
    with tempfile.TemporaryDirectory() as d:                 # a link where the note would be is not a note
        h = _harbor_trial(d)
        (h / "env-main").mkdir()
        os.symlink("/etc/hostname", h / "env-main" / "storage-exceeded.txt")
        assert bridge.disk_stop(h, json.loads((h / "result.json").read_text())) is None


def _r2s_task(d):
    td = Path(d) / "task"
    (td / "input").mkdir(parents=True)
    (td / "instruction.md").write_text("do it")
    (td / "judge_prompt.md").write_text("measure {QUERY}")
    (td / "gt").mkdir()
    (td / "gt" / "queries.json").write_text(json.dumps([{"id": "q1", "phrase": "x", "expected": 2.0, "unit": "cm"}]))
    (td / "task.json").write_text(json.dumps({"id": "mini", "instruction": "instruction.md",
                                              "judge": {"prompt": "judge_prompt.md", "queries": "gt/queries.json"}}))
    img = Path(d) / "judge.sif"
    img.write_bytes(b"not an image")
    return td, img


@case
def a_harbor_trial_stopped_for_disk_is_not_judged_even_with_no_output_and_a_harbor_reward_of_1():
    from r2s.judge import run_judges
    for output in (True, False):
        with tempfile.TemporaryDirectory() as d:
            h = _harbor_trial(d, "StorageLimitExceededError", output=output)
            td, img = _r2s_task(d)
            out = bridge.convert(h, td, Path(d) / "r2s-trial", image=str(img))
            assert out.get("stopped_for_disk") == "disk_limit" and out.get("not_scored") is True, out
            j = run_judges(Path(d) / "r2s-trial", "fake", {})
            assert [m["pending"] for m in j["measurements"]] == [True], j["measurements"]
            assert j["summary"]["accuracy"] is None, j["summary"]


@case
def a_harbor_trial_that_was_not_stopped_converts_as_before():
    with tempfile.TemporaryDirectory() as d:
        h = _harbor_trial(d)
        td, img = _r2s_task(d)
        out = bridge.convert(h, td, Path(d) / "r2s-trial", image=str(img))
        assert "stopped_for_disk" not in out and out["files"] == 1, out
    with tempfile.TemporaryDirectory() as d:                 # no output and no disk stop: refused, as before
        h = _harbor_trial(d, output=False)
        td, img = _r2s_task(d)
        try:
            bridge.convert(h, td, Path(d) / "r2s-trial", image=str(img))
            raise AssertionError("a trial with no output was converted")
        except SystemExit as e:
            assert "no collected /work/output" in str(e)


ok = sum(1 for _, good, _ in results if good)
for name, good, why in results:
    print(("PASS " if good else "FAIL ") + name + ("" if good else f"   [{why}]"))
print(f"{ok} of {len(results)} disk tests passed")
sys.exit(0 if ok == len(results) else 1)
