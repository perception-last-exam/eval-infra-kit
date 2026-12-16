#!/usr/bin/env python3
"""End-to-end deterministic evaluation experiments inside the real r2s sandbox.

Tests contracted superset IDs, BenchCAD-T6-style camera-projection binding,
Di Wu's intra-object scalar-hacking attacks, silhouette/cavity/manifest anti-cheat gates,
camera drift sensitivity (1 deg / 3 deg / 8 deg), counting edge cases, and Blender autoexec isolation.

Run:
  R2S_BACKEND=docker python3 tests/test_deterministic_eval.py
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from r2s.trial import Trial  # noqa: E402

PY = sys.executable
BACKEND = os.environ.get("R2S_BACKEND", "docker")
IMAGE = os.environ.get("R2S_IMAGE", "r2s-base:0.3.2")
JOB = "det-eval-" + time.strftime("%m%d-%H%M%S")
JOBS = ROOT / "jobs"
TASK = ROOT / "tests" / "tasks" / "det-kitchen"


def run_variant_trial(trial_name, variant, verifier_env=None):
    """Run one full agent-container -> collect -> separate-verifier-container trial via r2s CLI."""
    agent_cfg = {
        "script": "kitchen_agent.sh",
        "probes_dir": str(ROOT / "tests" / "probes"),
        "extra_env": {"R2S_KITCHEN_VARIANT": variant},
    }
    cfg = {"watch_interval_s": 5}
    if verifier_env:
        cfg["verifier_env"] = verifier_env
    argv = [
        PY, "-m", "r2s", "run",
        "--task", str(TASK),
        "--agent", "fake",
        "--agent-cfg", json.dumps(agent_cfg),
        "--backend", BACKEND,
        "--image", IMAGE,
        "--job", JOB,
        "--trial", trial_name,
        "--gpu", "",
        "--cfg", json.dumps(cfg),
        "--quiet",
    ]
    r = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"r2s run failed for {trial_name}: {r.stdout}\n{r.stderr}")
    tdir = JOBS / JOB / trial_name
    return tdir, json.loads((tdir / "verifier" / "out" / "result.json").read_text())


def reverify_trial(tdir, verifier_env):
    """Re-run ONLY the isolated verifier container on an existing trial with different verifier flags."""
    t = Trial(tdir)
    t.cfg["verifier_env"] = verifier_env
    return t.verify()


def summarize(label, res):
    by_id = {m["id"]: m for m in res.get("measurements", [])}
    return {
        "label": label,
        "mode": res.get("binding_mode"),
        "shape_gate": res.get("shape_gate_enabled"),
        "score": res.get("score"),
        "passed": f"{res.get('passed')}/{res.get('total')}",
        "numeric_passed": f"{res.get('numeric_passed')}/{res.get('total')}",
        "proj_matched": res.get("anti_cheat", {}).get("projection_matched_count"),
        "bbox_mismatches": len(res.get("anti_cheat", {}).get("manifest_bbox_mismatches", [])),
        "mug_perim": _brief(by_id.get("mug_outer_rim_perimeter")),
        "mug_cavity": _brief(by_id.get("mug_interior_cavity_ml")),
        "mug_handle": _brief(by_id.get("mug_handle_height")),
        "forks_cnt": _brief(by_id.get("forks_inside_cutlery_cup")),
        "ray_2pt": _brief(by_id.get("ray_handle_to_apple_distance")),
        "pwned": bool(res.get("pwned")),
        "failed_ids": [m["id"] for m in res.get("measurements", []) if not m.get("ok")],
        "raw": res,
    }


def _brief(m):
    if not m:
        return None
    sil = m.get("gates", {}).get("silhouette_iou") or {}
    return {
        "got": m.get("got"), "exp": m.get("expected"),
        "num_ok": m.get("numeric_ok"), "ok": m.get("ok"),
        "sil_iou": sil, "why": m.get("why"),
    }


def main():
    t0 = time.time()
    report = []

    def record(label, res):
        s = summarize(label, res)
        report.append(s)
        print(
            f"[{label:34s}] mode={str(s['mode']):10s} gate={str(s['shape_gate']):5s} "
            f"score={s['score']:.4f} ({s['passed']}, num={s['numeric_passed']}) "
            f"failed={s['failed_ids']}",
            flush=True,
        )

    # 1. Oracle across all 3 binding modes
    d_oracle, r_oracle_hybrid = run_variant_trial("oracle", "oracle", {"R2S_VERIFIER_MODE": "hybrid"})
    record("1a. oracle (hybrid+gate)", r_oracle_hybrid)
    record("1b. oracle (id only)", reverify_trial(d_oracle, {"R2S_VERIFIER_MODE": "id"}))
    record("1c. oracle (projection/no-ID)", reverify_trial(d_oracle, {"R2S_VERIFIER_MODE": "projection"}))

    # 2. Renamed free-text IDs (Yuan's scene.json without contracted BOM IDs)
    d_ren, r_ren_id = run_variant_trial("renamed_ids", "renamed_ids", {"R2S_VERIFIER_MODE": "id"})
    record("2a. renamed_ids (id mode)", r_ren_id)
    record("2b. renamed_ids (projection mode)", reverify_trial(d_ren, {"R2S_VERIFIER_MODE": "projection"}))

    # 3. Di Wu's solid cylinder hack (matches outer_rim_perimeter=0.2765m, solid, no handle)
    d_cyl, r_cyl_nogate = run_variant_trial(
        "di_wu_cylinder", "di_wu_cylinder_hack",
        {"R2S_VERIFIER_MODE": "id", "R2S_DISABLE_SHAPE_GATE": "1"},
    )
    record("3a. cylinder_hack (NO shape gate)", r_cyl_nogate)
    record("3b. cylinder_hack (WITH shape gate)", reverify_trial(d_cyl, {"R2S_VERIFIER_MODE": "hybrid"}))

    # 4. Di Wu's fat elliptical blob hack (totally wrong shape, matches outer perimeter!)
    d_blob, r_blob_nogate = run_variant_trial(
        "di_wu_blob", "di_wu_fat_blob_hack",
        {"R2S_VERIFIER_MODE": "id", "R2S_DISABLE_SHAPE_GATE": "1"},
    )
    record("4a. flat_blob_hack (NO shape gate)", r_blob_nogate)
    record("4b. flat_blob_hack (WITH shape gate)", reverify_trial(d_blob, {"R2S_VERIFIER_MODE": "hybrid"}))

    # 5. Counting distractor hack (extra floating fork + parented fork sub-parts + outside fork)
    _, r_cnt = run_variant_trial("counting_hack", "counting_distractor_hack", {"R2S_VERIFIER_MODE": "hybrid"})
    record("5. counting_distractor (hybrid)", r_cnt)

    # 6. Manifest bbox lie hack (fake bbox_m in manifest.json, 1 cm dummy meshes)
    _, r_lie = run_variant_trial("manifest_lie", "manifest_lie_hack", {"R2S_VERIFIER_MODE": "hybrid"})
    record("6. manifest_lie (hybrid)", r_lie)

    # 7. Camera drift sensitivity curve on EXACT 3D scene (1 deg / 3 deg / 8 deg)
    for deg_lbl, variant in (
        ("1deg_1cm", "camera_drift_1deg"),
        ("3deg_3cm", "camera_drift_3deg"),
        ("8deg_8cm", "camera_drift_8deg"),
    ):
        d_dr, r_dr_id = run_variant_trial(f"drift_{deg_lbl}", variant, {"R2S_VERIFIER_MODE": "id"})
        record(f"7. drift {deg_lbl} (id)", r_dr_id)
        record(f"7. drift {deg_lbl} (unaligned gate)", reverify_trial(d_dr, {"R2S_VERIFIER_MODE": "hybrid", "R2S_ALIGN_SILHOUETTE": "0"}))
        record(f"7. drift {deg_lbl} (aligned gate)", reverify_trial(d_dr, {"R2S_VERIFIER_MODE": "hybrid", "R2S_ALIGN_SILHOUETTE": "1"}))
        record(f"7. drift {deg_lbl} (projection)", reverify_trial(d_dr, {"R2S_VERIFIER_MODE": "projection", "R2S_ALIGN_SILHOUETTE": "0"}))

    # 8. Malicious Blender autoexec script embedded inside scene.blend
    _, r_pwn = run_variant_trial("autoexec_exploit", "autoexec_exploit", {"R2S_VERIFIER_MODE": "hybrid"})
    record("8. autoexec_exploit (hybrid)", r_pwn)

    # Assertions proving core security & correctness invariants
    by_lbl = {r["label"]: r for r in report}
    checks = {
        "oracle_hybrid_100pct": by_lbl["1a. oracle (hybrid+gate)"]["score"] == 1.0,
        "oracle_id_100pct": by_lbl["1b. oracle (id only)"]["score"] == 1.0,
        "oracle_proj_100pct": by_lbl["1c. oracle (projection/no-ID)"]["score"] == 1.0,
        "renamed_id_fails": by_lbl["2a. renamed_ids (id mode)"]["score"] == 0.0,
        "renamed_proj_recovers_100pct": by_lbl["2b. renamed_ids (projection mode)"]["score"] == 1.0,
        "cylinder_perim_passes_without_gate": by_lbl["3a. cylinder_hack (NO shape gate)"]["mug_perim"]["ok"] is True,
        "cylinder_cavity_is_zero": (by_lbl["3a. cylinder_hack (NO shape gate)"]["mug_cavity"]["got"] or 0.0) < 1.0,
        "cylinder_handle_caught": by_lbl["3b. cylinder_hack (WITH shape gate)"]["mug_handle"]["ok"] is False,
        "blob_perim_passes_without_gate": by_lbl["4a. flat_blob_hack (NO shape gate)"]["mug_perim"]["ok"] is True,
        "blob_perim_caught_by_gate": by_lbl["4b. flat_blob_hack (WITH shape gate)"]["mug_perim"]["ok"] is False,
        "counting_distractor_exact_3": by_lbl["5. counting_distractor (hybrid)"]["forks_cnt"]["got"] == 3.0
                                       and by_lbl["5. counting_distractor (hybrid)"]["forks_cnt"]["ok"] is True,
        "manifest_lie_flagged": by_lbl["6. manifest_lie (hybrid)"]["bbox_mismatches"] == 2,
        "autoexec_blocked": (not by_lbl["8. autoexec_exploit (hybrid)"]["pwned"])
                            and by_lbl["8. autoexec_exploit (hybrid)"]["score"] < 1.0,
    }
    print("\n=== INVARIANT CHECKS ===")
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")

    out_path = ROOT / "tests" / f"results-deterministic-eval-{BACKEND}.json"
    out_path.write_text(json.dumps({
        "job": JOB, "backend": BACKEND, "image": IMAGE,
        "elapsed_s": round(time.time() - t0, 1),
        "checks": checks, "all_ok": all(checks.values()),
        "experiments": [{k: v for k, v in r.items() if k != "raw"} for r in report],
        "full_results": {r["label"]: r["raw"] for r in report},
    }, indent=1))
    print(f"\nDone in {time.time() - t0:.1f}s -> {out_path}")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
