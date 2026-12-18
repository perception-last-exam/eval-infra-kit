#!/usr/bin/env python3
"""Leaderboard rows from judged trials: accuracy at three levels, plus tokens and cost summed the way the
Terminal-Bench leaderboard sums them (harbor-framework/terminal-bench, leaderboard/src/leaderboard/core/metrics.py).

  python harbor/leaderboard.py <dir> [<dir> ...] [--judge <label>] [--json board.json] [--md board.md]

Each <dir> is searched for judged trials: r2s trial folders made by to_r2s_trial.py (harbor_trial.json beside the
output) and judged with `r2s judge` (judge/<label>/scores.json; the newest label unless --judge names one). Rows
group trials by agent, model and effort.

Per trial, from the Harbor record (agent_result, which Harbor's agent adapter fills from the agent's own logs):
  input tokens, cache reads included; cache reads; output tokens, thinking included; cost_usd.
A trial whose cost Harbor left empty is priced from those totals with LiteLLM's list prices (uncached input, cache
reads and output, each at its rate), as Harbor prices Antigravity, and is marked repriced.

Per row, as Terminal-Bench: totals over every trial that ran, judged or not (Tokens = input + output, cache reads
being part of input; Cost = sum of cost_usd), the number of trials and the mean trial time (Harbor's started_at to
finished_at). Accuracy: the mean over judged trials, with a 95% CI from the per-scene variance formula
s^2 = (1/n^2) sum_i var_i / k_i (Terminal-Bench's, for scores that are fractions), given only when every scene has at
least two trials. Judging (our central judge's tokens and estimated cost) is reported apart: it is the cost of
scoring, not the agent's.
"""
import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from r2s_harbor.prices import EFFORT_SUFFIX, litellm_price, litellm_version  # noqa: E402


# ---------------------------------------------------------------- display, as on the Terminal-Bench board
def human_count(n):
    if n is None:
        return "—"
    n = int(n)
    for unit, div in (("B", 1_000_000_000), ("M", 1_000_000), ("K", 1_000)):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}"
    return str(n)


def display_cost(cost):
    if cost is None:
        return "—"
    return f"${cost / 1000:.1f}k" if cost >= 1000 else f"${cost:.2f}"


def pct(x):
    return "—" if x is None else f"{100 * x:.1f}%"


# ---------------------------------------------------------------- prices
def price_totals(model, n_input, n_cached, n_output):
    """(USD, LiteLLM key) for these totals at list prices, or (None, None) if the model is not in the table."""
    key, p = litellm_price(model)
    if p is None:
        return None, None
    i = p.get("input_cost_per_token") or 0.0
    o = p.get("output_cost_per_token") or 0.0
    c = p.get("cache_read_input_token_cost") or i
    return max(0, (n_input or 0) - (n_cached or 0)) * i + (n_cached or 0) * c + (n_output or 0) * o, key


def judge_usage(u):
    """(input incl. cache reads, cache reads, output, cost or None) from an r2s judge usage record, any of its CLIs."""
    if not isinstance(u, dict):
        return 0, 0, 0, None
    g = lambda k: int(u.get(k) or 0)
    if "cache_read_input_tokens" in u:                         # Claude Code: input_tokens excludes the cache
        return (g("input_tokens") + g("cache_read_input_tokens") + g("cache_creation_input_tokens"),
                g("cache_read_input_tokens"), g("output_tokens"), u.get("cost_usd"))
    if "cache_read_tokens" in u:                               # Antigravity: input_tokens excludes the cache
        return g("input_tokens") + g("cache_read_tokens"), g("cache_read_tokens"), g("output_tokens"), None
    return g("input_tokens"), g("cached_input_tokens"), g("output_tokens"), None    # Codex: input includes it


# ---------------------------------------------------------------- one trial
def seconds(a, b):
    try:
        f = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (f(b) - f(a)).total_seconds()
    except (AttributeError, TypeError, ValueError):
        return None


def read_trial(d, judge_label=None):
    h = json.loads((d / "harbor_trial.json").read_text())
    r = h.get("result.json") or {}
    cfg = (r.get("config") or {}).get("agent") or (h.get("config.json") or {}).get("agent") or {}
    info = r.get("agent_info") or {}
    a = r.get("agent_result") or {}
    model = (info.get("model_info") or {}).get("name") or (cfg.get("model_name") or "").split("/", 1)[-1] or None
    effort = (cfg.get("kwargs") or {}).get("reasoning_effort")
    price_model = model
    if effort is None and model and EFFORT_SUFFIX.search(model):          # agy: the level is part of the model name
        effort = EFFORT_SUFFIX.search(model).group(0)[1:]
        model = EFFORT_SUFFIX.sub("", model)
    t = {"trial": d.name, "harbor_trial": r.get("trial_name"), "agent": info.get("name") or cfg.get("name"),
         "model": model, "effort": effort, "scene": None,
         "input_tokens": a.get("n_input_tokens"), "cached_input_tokens": a.get("n_cache_tokens"),
         "output_tokens": a.get("n_output_tokens"), "cost_usd": a.get("cost_usd"), "repriced": False,
         "usage_note": ((a.get("metadata") or {}).get("r2s_usage") or {}).get("cost"),
         "duration_sec": seconds(r.get("started_at"), r.get("finished_at"))}
    if t["cost_usd"] is None and t["input_tokens"] is not None:
        t["cost_usd"], key = price_totals(price_model, t["input_tokens"], t["cached_input_tokens"], t["output_tokens"])
        t["repriced"] = key
    labels = sorted((d / "judge").glob("*/scores.json"), key=lambda p: p.stat().st_mtime)
    if judge_label:
        labels = [p for p in labels if p.parent.name == judge_label]
    t["judged"] = False
    if labels:
        s = json.loads(labels[-1].read_text())
        sm = s.get("summary") or {}
        t["scene"], t["judge"] = s.get("task"), s.get("judge") or {}
        groups = sm.get("groups") or {}
        pending = bool(sm.get("pending")) or any(v is None for v in groups.values())
        if not pending and sm.get("measurements_scored"):
            t["judged"] = True
            t["measurement_score"] = sm["measurements_correct"] / sm["measurements_scored"]
            t["object_score"] = sm.get("groups_passed", 0) / len(groups) if groups else None
            t["scene_score"] = 1.0 if sm.get("scene_pass") else 0.0
            t["measurements"] = f'{sm["measurements_correct"]}/{sm["measurements_scored"]}'
            t["objects"] = f'{sm.get("groups_passed", 0)}/{len(groups)}'
            t["counts"] = (sm["measurements_correct"], sm["measurements_scored"], sm.get("groups_passed", 0), len(groups))
        ji = jc = jo = 0
        jcost, jmodel = 0.0, (s.get("judge") or {}).get("model")
        own_costs = []
        for m in s.get("measurements") or []:
            i, c, o, cost = judge_usage((m.get("judge") or {}).get("usage"))
            ji, jc, jo = ji + i, jc + c, jo + o
            if cost is not None:
                own_costs.append(float(cost))
        if own_costs:
            jcost = sum(own_costs)
        else:
            jcost, _ = price_totals(jmodel, ji, jc, jo)
        t.update(judge_input_tokens=ji, judge_cached_input_tokens=jc, judge_output_tokens=jo, judge_cost_usd=jcost)
    return t


# ---------------------------------------------------------------- rows
def mean_ci(trials, key):
    """(mean over trials, 95% CI half-width or None). CI as Terminal-Bench's, per scene: (1/n^2) sum var_i / k_i with
    the unbiased variance of the scene's trial scores; None unless every scene has two or more trials."""
    vals = [t for t in trials if t.get("judged") and t.get(key) is not None]
    if not vals:
        return None, None
    mean = sum(t[key] for t in vals) / len(vals)
    by = defaultdict(list)
    for t in vals:
        by[t["scene"]].append(t[key])
    if any(len(v) < 2 for v in by.values()):
        return mean, None
    var = sum((sum((x - sum(v) / len(v)) ** 2 for x in v) / (len(v) - 1)) / len(v) for v in by.values()) / len(by) ** 2
    return mean, 1.96 * math.sqrt(var)


def build_rows(trials):
    groups = defaultdict(list)
    for t in trials:
        groups[(t["agent"], t["model"], t["effort"])].append(t)
    rows = []
    for (agent, model, effort), ts in groups.items():
        priced = [t for t in ts if t["cost_usd"] is not None]
        tin = sum(t["input_tokens"] or 0 for t in ts)
        tout = sum(t["output_tokens"] or 0 for t in ts)
        cost = round(sum(t["cost_usd"] for t in priced), 2) if priced else None
        durs = [t["duration_sec"] for t in ts if t["duration_sec"] is not None]
        m, m_ci = mean_ci(ts, "measurement_score")
        o, _ = mean_ci(ts, "object_score")
        s, _ = mean_ci(ts, "scene_score")
        judged = [t for t in ts if t.get("judged")]
        jcosts = [t["judge_cost_usd"] for t in ts if t.get("judge_cost_usd") is not None]
        counts = [sum(t["counts"][i] for t in judged) for i in range(4)]
        rows.append({
            "agent": agent, "model": model, "effort": effort,
            "measurement_accuracy": m, "measurement_accuracy_ci95_half_width": m_ci,
            "object_accuracy": o, "scene_accuracy": s,
            "measurements_correct": counts[0], "measurements_scored": counts[1], "objects_passed": counts[2], "objects": counts[3],
            "scenes_passed": sum(1 for t in judged if t["scene_score"]),
            "n_trials": len(ts), "n_judged": len(judged), "n_scenes": len({t["scene"] for t in ts}),
            "input_tokens": tin, "cached_input_tokens": sum(t["cached_input_tokens"] or 0 for t in ts),
            "output_tokens": tout, "total_tokens": tin + tout,
            "total_cost_usd": cost, "cost_coverage": f"{len(priced)}/{len(ts)}",
            "cost_per_trial_usd": round(cost / len(priced), 2) if priced else None,
            "repriced_trials": sum(1 for t in ts if t["repriced"]),
            "usage_notes": sorted({t["usage_note"] for t in ts if t.get("usage_note")}),
            "avg_trial_duration_sec": round(sum(durs) / len(durs), 1) if durs else None,
            "judge_total_tokens": sum((t.get("judge_input_tokens") or 0) + (t.get("judge_output_tokens") or 0) for t in ts),
            "judge_cost_usd": round(sum(jcosts), 2) if jcosts else None,
        })
    rows.sort(key=lambda r: (r["measurement_accuracy"] is None, -(r["measurement_accuracy"] or 0)))
    return rows


def markdown(rows, trials):
    names = {"codex": "Codex", "claude-code": "Claude Code", "antigravity-cli": "Antigravity CLI"}
    out = ["| Rank | Model | Agent | Effort | Measurements | Objects | Scenes | Trials | Tokens | Cost | Cost per trial "
           "| Avg time | Judging |", "|" + "---|" * 13]
    for i, r in enumerate(rows, 1):
        ci = r["measurement_accuracy_ci95_half_width"]
        meas = pct(r["measurement_accuracy"]) + (f" ± {100 * ci:.1f}%" if ci is not None else "") + \
            (f" ({r['measurements_correct']}/{r['measurements_scored']})" if r["n_judged"] else "")
        obj = pct(r["object_accuracy"]) + (f" ({r['objects_passed']}/{r['objects']})" if r["n_judged"] else "")
        scn = pct(r["scene_accuracy"]) + (f" ({r['scenes_passed']}/{r['n_judged']})" if r["n_judged"] else "")
        cost = display_cost(r["total_cost_usd"]) + ("" if r["cost_coverage"].split("/")[0] == r["cost_coverage"].split("/")[1]
                                                    else f" ({r['cost_coverage']} priced)")
        mins = f"{r['avg_trial_duration_sec'] / 3600:.1f} h" if r["avg_trial_duration_sec"] else "—"
        out.append(f"| {i} | {r['model']} | {names.get(r['agent'], r['agent'])} | {r['effort'] or '—'} | {meas} | {obj} "
                   f"| {scn} | {r['n_judged']}/{r['n_trials']} | {human_count(r['total_tokens'])} | {cost} "
                   f"| {display_cost(r['cost_per_trial_usd'])} | {mins} | {display_cost(r['judge_cost_usd'])} |")
    out += ["", "| Trial | Scene | Model | Measurements | Objects | Scene | Input (cache reads) | Output | Cost | Time |",
            "|" + "---|" * 10]
    for t in sorted(trials, key=lambda t: (t["model"] or "", t["scene"] or "")):
        cost = display_cost(t["cost_usd"]) + (" (repriced)" if t["repriced"] else "")
        out.append(f"| {t['trial']} | {t['scene'] or '—'} | {t['model']} | {t.get('measurements', '—')} | {t.get('objects', '—')} "
                   f"| {('pass' if t.get('scene_score') else 'fail') if t.get('judged') else 'not judged'} "
                   f"| {human_count(t['input_tokens'])} ({human_count(t['cached_input_tokens'])}) | {human_count(t['output_tokens'])} "
                   f"| {cost} | {(t['duration_sec'] or 0) / 3600:.1f} h |")
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("dirs", nargs="+", type=Path)
    ap.add_argument("--judge", help="judge label (folder under judge/); default: each trial's newest")
    ap.add_argument("--json", type=Path)
    ap.add_argument("--md", type=Path)
    a = ap.parse_args()
    found = []
    for d in a.dirs:
        found += [p.parent for p in ([d / "harbor_trial.json"] if (d / "harbor_trial.json").is_file() else d.rglob("harbor_trial.json"))]
    trials = [read_trial(d, a.judge) for d in sorted(set(found))]
    if not trials:
        raise SystemExit("no judged trials (folders with harbor_trial.json) under " + ", ".join(map(str, a.dirs)))
    rows = build_rows(trials)
    board = {"rows": rows, "trials": trials, "price_table": litellm_version(),
             "method": "Terminal-Bench leaderboard totals (core/metrics.py): Tokens = input (cache reads included) + output; "
                       "Cost = sum of each trial's cost_usd; every trial that ran counts."}
    md = markdown(rows, trials)
    if a.json:
        a.json.write_text(json.dumps(board, indent=1, default=str))
    if a.md:
        a.md.write_text(md)
    print(md)


if __name__ == "__main__":
    main()
