#!/usr/bin/env python3
"""Run run_pipeline.sh and round2b_driver's solver/judge functions against a stub `codex` (no model use).

Checks: sessions run outside the runs folder and cannot list each other; the judge gets only submission/
(read-only) and, for a set-of-mark query, som.png plus `-i som.png`; R2S_JUDGES sessions per query version;
judge files come back to judge/<q>/k<i>/; summarize.py reads the result.  Run: python3 runs/tests/test_drivers_stub.py
"""
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RUNS = Path(__file__).resolve().parents[1]

STUB = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
prompt = a[-1]
cwd = Path.cwd()
try:
    sib = sorted(os.listdir(".."))
except PermissionError:
    sib = "denied"
info = {"cwd": str(cwd), "files": sorted(os.listdir(".")), "list_parent": sib, "image": a[a.index("-i") + 1] if "-i" in a else None}
if prompt.startswith("You are measuring"):
    try:
        (cwd / "submission" / "x").write_text("x")
        info["submission_writable"] = True
    except OSError:
        info["submission_writable"] = False
    (cwd / "views").mkdir()
    (cwd / "views" / "check.png").write_bytes(b"png")
    (cwd / "result.json").write_text(json.dumps({"value": 41, "unit": "cm", "status": "ok", "notes": json.dumps(info)}))
else:
    (cwd / "output").mkdir()
    (cwd / "output" / "manifest.json").write_text(json.dumps({"entities": []}))
    (cwd / "output" / "NOTES.md").write_text(json.dumps(info))
print(json.dumps({"type": "thread.started", "thread_id": "t1"}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))
'''


def setup(td):
    bin_ = td / "bin"
    bin_.mkdir()
    (bin_ / "codex").write_text(STUB)
    (bin_ / "codex").chmod(0o755)
    runs, ex = td / "runs", td / "examples"
    (runs / "_videos").mkdir(parents=True)
    (runs / "_videos" / "scene-a.mp4").write_bytes(b"video")
    sj = ex / "yuzhou" / "scene-a" / "scene.json"
    sj.parent.mkdir(parents=True)
    (sj.parent / "marks.png").write_bytes(b"png")
    sj.write_text(json.dumps({"scope": "the desk", "queries": [
        {"query_id": "scene-a-q1", "kind": "distance", "gt_value": 0.40, "gt_unit": "m", "what_to_measure": "the gap in m"},
        {"query_id": "scene-a-q2", "kind": "distance", "gt_value": 0.40, "gt_unit": "m", "what_to_measure": "marks 1 to 2 in m",
         "som_image": "marks.png"}]}))
    jp = runs / "scene-a" / "judge-prompts"
    jp.mkdir(parents=True)
    for q, som in (("scene-a-q1", False), ("scene-a-q2", True)):
        args = ["python3", str(RUNS.parent / "prompts" / "round2" / "prompts.py"), "judge", "--scene", str(sj), "--query", q]
        for suf, opt in (("", []), (".strict", ["--option", "parts=strict"])):
            (jp / f"{q}{suf}.md").write_text(subprocess.check_output(args + opt, text=True))
        if som:
            (jp / f"{q}.som.png").write_bytes(b"png")
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", R2S_RUNS=str(runs), R2S_EXAMPLES=str(ex),
               R2S_SCRATCH=str(td / "sessions"), R2S_JUDGES="2")
    return runs, env


def check_run(d, n_judges, scratch):
    notes = json.loads((d / "solver" / "output" / "NOTES.md").read_text())
    assert notes["files"] == ["input.mp4"], notes
    assert notes["list_parent"] == "denied", notes                      # cannot list the other sessions
    assert Path(notes["cwd"]).parent == scratch, notes
    for q, som in (("scene-a-q1", False), ("scene-a-q2", True)):
        for suf in ("", ".strict"):
            ks = sorted((d / "judge" / f"{q}{suf}").glob("k*"))
            assert len(ks) == n_judges, (q, suf, ks)
            for k in ks:
                r = json.loads((k / "result.json").read_text())
                info = json.loads(r["notes"])
                want = ["som.png", "submission"] if som else ["submission"]
                assert info["files"] == want, info
                assert info["image"] == ("som.png" if som else None), info
                assert info["list_parent"] == "denied" and info["submission_writable"] is False, info
                assert (k / "views" / "check.png").exists() and not (k / "submission").exists()
    scratch.chmod(0o700)  # the root is unlistable on purpose; open it to look
    left = list(scratch.iterdir())
    scratch.chmod(0o300)
    assert not left, f"session folders left behind: {left}"


def main():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        runs, env = setup(td)
        scratch = td / "sessions" / "r2s-sessions"
        # 1. run_pipeline.sh
        subprocess.run(["bash", str(RUNS / "run_pipeline.sh"), "scene-a", "any", "0"], env=env, check=True)
        check_run(runs / "scene-a" / "any", 2, scratch)
        print("PASS  run_pipeline.sh")
        # 2. round2b_driver.run_solver + run_judge
        os.environ.update(env)
        sys.path.insert(0, str(RUNS))
        import round2b_driver as d2
        d2.N_JUDGES = 2
        futures = []
        with ThreadPoolExecutor(2) as pool:
            d2.run_solver("codex", "scene-a", "openusd", pool, futures)
            for f in futures:
                f.result()
        check_run(runs / "scene-a" / "codex-openusd", 2, scratch)
        print("PASS  round2b_driver run_solver/run_judge")
        # 3. summarize reads both
        subprocess.run([sys.executable, str(RUNS / "summarize.py")], env=env, check=True, capture_output=True)
        rows = {r["run"]: r for r in json.loads((runs / "summary.json").read_text())}
        for run in ("any", "codex-openusd"):
            js = [j for j in rows[run]["judges"]]
            assert len(js) == 4 and all(j["state"] == "decided" and j["n_decided"] == 2 and j["correct10"] for j in js), js
        print("PASS  summarize.py on the driver output")
        scratch.chmod(0o700)


if __name__ == "__main__":
    main()
