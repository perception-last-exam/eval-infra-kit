#!/usr/bin/env python3
"""Summarize the round-2 prompt test runs: solver status, format check, judge values, error vs GT.
Writes summary.json and runs-fragment.html into the runs folder ($R2S_RUNS)."""
import html
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol  # noqa: E402

KIT = Path(__file__).resolve().parents[1]  # the eval-infra-kit checkout
R = Path(os.environ.get("R2S_RUNS", KIT.parent / "round2-runs"))  # run folders, _videos/, _bin/ (ffmpeg)
K = KIT / "prompts" / "round2"
EXAMPLES = Path(os.environ.get("R2S_EXAMPLES", KIT.parent / "registry-demo" / "_examples"))  # <person>/<scene_id>/scene.json
PY = os.environ.get("R2S_CHECK_PYTHON", sys.executable)  # a Python with what check_output.py needs
FRAG = R / "runs-fragment.html"  # HTML table of the runs, for embedding in a review page
VARIANTS = ("blender", "openusd", "any")
REAL_GT = {"demo-diwu-s01-q1"}  # Di Wu's recorded 250 mL; the other demo GT values are illustrative


def tokens(jsonl):
    tot = {"input": 0, "cached": 0, "output": 0}
    n_cmd = 0
    if not jsonl.exists():
        return tot, 0
    for line in jsonl.open():
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("type") == "turn.completed":
            u = e.get("usage", {})
            tot["input"] += u.get("input_tokens", 0)
            tot["cached"] += u.get("cached_input_tokens", 0)
            tot["output"] += u.get("output_tokens", 0)
        if e.get("type") == "item.completed" and e.get("item", {}).get("type") == "command_execution":
            n_cmd += 1
    return tot, n_cmd


def minutes(a, b):
    try:
        return round((datetime.fromisoformat(b.read_text().strip()) - datetime.fromisoformat(a.read_text().strip())).total_seconds() / 60)
    except Exception:
        return None


def find_runs():
    """Every <scene>/<run> folder in R whose scene has a scene.json under EXAMPLES. <run> is a variant
    (round 1) or <agent>-<variant> (later rounds)."""
    runs = []
    for sd in sorted(p for p in R.iterdir() if p.is_dir() and not p.name.startswith("_")):
        sj = next(EXAMPLES.glob(f"*/{sd.name}/scene.json"), None)
        if sj is None:
            continue
        for d in sorted(p for p in sd.iterdir() if p.is_dir() and (p / "solver").is_dir()):
            agent, _, variant = d.name.rpartition("-")
            if variant in VARIANTS:
                runs.append((sd.name, sj, d, agent or "codex", variant))
    return runs


def judge_results(jd):
    """result.json of each judge run of one query version: judge/<name>/k<i>/result.json, or the
    single-run layout judge/<name>/result.json of rounds 1 and 2b. Absent or unreadable -> None."""
    runs = sorted((p for p in jd.glob("k*") if p.is_dir() and p.name[1:].isdigit()), key=lambda p: int(p.name[1:])) or [jd]
    out = []
    for d in runs:
        try:
            out.append(json.loads((d / "result.json").read_text()))
        except Exception:
            out.append(None)
    return out


def main(min_judges=int(os.environ.get("R2S_MIN_JUDGES", "1"))):
    env = dict(os.environ, PATH=f"{R}/_bin:" + os.environ["PATH"])
    out = []
    for scene, sj_path, d, agent, v in find_runs():
        sj = json.loads(sj_path.read_text())
        qs = {q["query_id"]: q for q in sj["queries"]}
        log = d / "logs"
        row = {"scene": scene, "run": d.name, "agent": agent, "variant": v}
        row["solver_exit"] = (log / "solver.exit").read_text().strip() if (log / "solver.exit").exists() else None
        row["solver_min"] = minutes(log / "solver.start", log / "solver.end") if (log / "solver.end").exists() else None
        row["tokens"], row["commands"] = tokens(log / "solver.jsonl")
        resumes = sorted(log.glob("solver-resume*.jsonl"), key=lambda p: int(p.stem.replace("solver-resume", "")))
        for rp in resumes:
            tk, nc = tokens(rp)
            row["commands"] += nc
            for k in tk:
                row["tokens"][k] += tk[k]
            m = minutes(rp.with_suffix(".start"), rp.with_suffix(".end"))
            if m is not None and row["solver_min"] is not None:
                row["solver_min"] += m
        row["resumes"] = len(resumes)
        sj_log = resumes[-1] if resumes else log / "solver.jsonl"
        row["limit_hit"] = sj_log.exists() and "usage limit" in sj_log.read_text()[-4000:]
        o = d / "solver" / "output"
        if o.is_dir():
            r = subprocess.run([PY, str(K / "check_output.py"), str(o), "--video", str(d / "solver" / "input.mp4"), "--variant", v, "--json"],
                               capture_output=True, text=True, env=env, timeout=1800)
            try:
                row["check"] = json.loads(r.stdout)
            except Exception:
                row["check"] = {"errors": [f"checker crashed: {r.stderr[-300:]}"], "warnings": [], "info": {}}
            row["files"] = sorted(p.name for p in o.iterdir())
            try:
                row["scene_size_mb"] = round(sum(f.stat().st_size for f in o.rglob("*") if f.is_file()) / 1e6, 1)
            except Exception:
                pass
        judges = []
        for qid, q in qs.items():
            for ver, suf in (("lenient", ""), ("strict", ".strict")):
                jd = d / "judge" / (qid + suf)
                j = {"query_id": qid, "version": ver, "kind": q.get("kind"), "gt": q.get("gt_value"),
                     "unit": q.get("gt_unit"), "gt_real": qid in REAL_GT}
                ex = log / f"judge-{qid}{suf}.exit"
                j["exit"] = ex.read_text().strip() if ex.exists() else None
                if not jd.is_dir():
                    j["state"] = "not_run"
                    judges.append(j)
                    continue
                results = judge_results(jd)
                reads = [protocol.reading(rj, q.get("gt_unit")) for rj in results]
                verdict = protocol.decide(reads, q.get("gt_value"), q.get("gt_unit"), min_judges, q.get("gt_abs_tol"))
                j.update(verdict)
                j["readings"] = reads
                first = next((rj for rj in results if isinstance(rj, dict)), {})
                j.update({"value": verdict.get("median_value"), "status": ",".join(sorted({r.get("status") or r["state"] for r in reads})),
                          "judge_unit": q.get("gt_unit"), "entities": first.get("entities"), "method": first.get("method"),
                          "notes": first.get("notes"), "frame": first.get("frame")})
                j["value_in_gt_unit"] = verdict.get("median_value")
                if verdict["state"] == "decided":
                    j["rel_err"] = verdict["error"]  # None when the median judge reported missing/invalid
                    j["correct10"] = verdict["correct"]
                judges.append(j)
        row["judges"] = judges
        out.append(row)
    (R / "summary.json").write_text(json.dumps(out, indent=1, default=str))
    (R / "release_bar.json").write_text(json.dumps(release_bar(out), indent=1))
    FRAG.write_text(fragment(out))
    print(json.dumps([{k: r.get(k) for k in ("scene", "run", "solver_exit", "solver_min")} for r in out]))


def release_bar(rows):
    """Per query and judge version: does every attempt of every run fail it? None while any attempt is pending
    or rests on fewer than protocol.RELEASE_MIN_JUDGES judges. Only gt_real queries can meet the bar."""
    by = {}
    for r in rows:
        for j in r["judges"]:
            if j.get("state") != "not_run":
                by.setdefault((j["query_id"], j["version"]), []).append(j)
    return [{"query_id": q, "version": v, "gt_real": js[0]["gt_real"], "attempts": len(js),
             "all_wrong": protocol.release_bar(js), "pending": sum(j.get("state") != "decided" for j in js),
             "fewest_judges": min(j.get("n_decided", 0) for j in js)} for (q, v), js in sorted(by.items())]


def fragment(rows):
    e = html.escape
    parts = ['<p>Two of your scenes × three solver variants, each in a fresh Codex session (gpt-6.1-sol, reasoning effort max). '
             'Codex ran in its workspace-write sandbox, which only writes inside its run folder, with network on for installs. '
             'Then two fresh judge sessions per query (same model and effort), lenient and strict about parts that were not modelled, each seeing only <code>submission/</code>.</p>',
             '<p class="small">Ground truth: <b>demo-diwu-s01-q1</b> (250 mL) is Di Wu\'s recorded value. The other GT numbers in these demo records are '
             'illustrative, so their errors test the pipeline, not the model.</p>']
    note = R / "status_note.html"
    if note.exists():
        parts.insert(1, note.read_text())
    for scene in dict.fromkeys(r["scene"] for r in rows):
        parts.append(f"<h3>{e(scene)}</h3>")
        for r in [x for x in rows if x["scene"] == scene]:
            c = r.get("check", {})
            info = c.get("info", {})
            st = ("done" if r["solver_exit"] == "0" else f"exit {r['solver_exit']}") if r["solver_exit"] is not None else "running"
            if r.get("limit_hit"):
                st = "stopped by the Codex usage limit"
            t = r["tokens"]
            parts.append(f'<h4>{e(r["run"])} · solver {e(st)}'
                         + (f' · {r["solver_min"]} min' if r.get("solver_min") is not None else "")
                         + (f' (resumed {r["resumes"]}×)' if r.get("resumes") else "")
                         + f' · {r["commands"]} commands' + (f' · {t["output"]:,} output tokens' if t["output"] else '') + '</h4>')
            li = []
            if r.get("files") is not None:
                li.append(f"<li><b>Output:</b> {e(', '.join(r['files']))}"
                          + (f" ({r['scene_size_mb']} MB)" if r.get("scene_size_mb") is not None else "") + "</li>")
                li.append(f"<li><b>Scene:</b> {info.get('entities', 0)} entities ({info.get('parts', 0)} parts); types {e(', '.join(info.get('types', [])))}; "
                          f"{info.get('entities_resolved', '?')} resolve to geometry; camera frames {info.get('camera_frames', '?')}; "
                          f"fx at frame 0 {e(str(round(info['fx_frame0'], 1)) if isinstance(info.get('fx_frame0'), (int, float)) else '?')} px</li>")
                errs, warns = c.get("errors", []), c.get("warnings", [])
                fmt = ('<span class="ok">format OK</span>' if not errs else
                       f'<span class="bad">{len(errs)} format error(s)</span>: ' + e("; ".join(errs[:4])))
                if warns:
                    fmt += ' · <span class="warn">warnings</span>: ' + e("; ".join(warns[:3]))
                if r["solver_exit"] is None:
                    fmt = "runs when the solver finishes (output so far is partial)"
                elif r.get("limit_hit"):
                    fmt = ("partial output; it stopped before its final steps. " + fmt)
                li.append(f"<li><b>Format check:</b> {fmt}</li>")
            parts.append('<ul class="tight">' + "".join(li) + "</ul>")
            qids = list(dict.fromkeys(j["query_id"] for j in r["judges"]))
            lines = []
            for qid in qids:
                js = {j["version"]: j for j in r["judges"] if j["query_id"] == qid}
                any_j = js.get("lenient") or js.get("strict")
                if all(j.get("state") == "not_run" and j.get("exit") is None for j in js.values()):
                    continue
                def one(j):
                    if j.get("state") == "not_run":
                        if j.get("exit") is not None:
                            lj = R / r["scene"] / r["run"] / "logs" / f"judge-{j['query_id']}{'' if j['version'] == 'lenient' else '.strict'}.jsonl"
                            why = "refused by the Codex usage limit" if lj.exists() and "usage limit" in lj.read_text() else f"exit {e(str(j.get('exit')))}"
                            return f"{j['version']}: not run ({why})"
                        return f"{j['version']}: running"
                    if j.get("state") == "pending":
                        return f"{j['version']}: <span class=\"warn\">pending</span> ({e(j.get('why', ''))}); rerun the judge"
                    v = j.get("value")
                    val = "null" if v is None else (f"{v:g}" if isinstance(v, (int, float)) else e(str(v)))
                    err = (f", {j['rel_err'] * 100:.1f}% off" if j.get("error_kind") == "relative" else f", off by {j['rel_err']:g}") if j.get("rel_err") is not None else ""
                    verdict = '<span class="ok">within 10%</span>' if j.get("correct10") else '<span class="bad">wrong</span>'
                    k = f" · median of {j['n_decided']} judges" if j.get("n_decided", 1) > 1 else ""
                    flag = ' · <span class="warn">judges disagree: reword the query</span>' if j.get("judges_disagree") else ""
                    return f"{j['version']}: {val} {e(j.get('judge_unit') or j['unit'])}{err} · {verdict}{k}{flag} · status {e(str(j.get('status')))}"
                gt = f"GT {any_j['gt']:g} {e(str(any_j['unit']))}" if isinstance(any_j["gt"], (int, float)) else f"GT {e(str(any_j['gt']))}"
                gt = gt + ("" if any_j["gt_real"] else " (illustrative)")
                meth = (js.get("lenient") or {}).get("method") or (js.get("strict") or {}).get("method") or ""
                lines.append(f"<li><b>{e(qid.split('-')[-1])} {e(any_j['kind'] or '')}</b>, {gt}<br>"
                             + "<br>".join(one(js[k]) for k in ("lenient", "strict") if k in js)
                             + (f'<br><span class="small">How: {e(meth[:260])}</span>' if meth else "") + "</li>")
            if lines:
                parts.append('<ul class="tight">' + "".join(lines) + "</ul>")
    return "\n".join(parts)


if __name__ == "__main__":
    main()
