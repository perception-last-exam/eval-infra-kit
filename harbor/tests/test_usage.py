"""Unit tests for tokens and cost (no model, no container): Antigravity is priced under LiteLLM's key for its model,
its usage is counted across usage-limit resumes, and harbor/leaderboard.py sums trials as the Terminal-Bench
leaderboard does (Tokens = input, cache reads included, + output; Cost = sum of cost_usd; every trial counts).

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_usage.py
"""
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harbor.models.agent.context import AgentContext  # noqa: E402
from r2s_harbor import agents  # noqa: E402
from r2s_harbor import prices as P  # noqa: E402
import leaderboard as lb  # noqa: E402

results = []


def check(name, ok, detail=""):
    ok = bool(ok)
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f": {detail}" if detail else ""))


def step(conv, idx, inp, out, cache, think=0):
    return json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": idx, "state": "DONE",
                       "usage": {"input_tokens": inp, "output_tokens": out, "thinking_tokens": think,
                                 "cache_read_tokens": cache, "total_tokens": inp + out}}})


def result(inp, out, cache):
    return json.dumps({"event": "result", "result": {"usage": {"input_tokens": inp, "output_tokens": out, "cache_read_tokens": cache}}})


def agy_usage(files):
    with tempfile.TemporaryDirectory() as d:
        for name, lines in files.items():
            (Path(d) / name).write_text("\n".join(lines) + "\n")
        a = agents.AntigravityLogin(logs_dir=Path(d), model_name="gemini-4-carbon-high")
        c = AgentContext()
        a.populate_context_post_run(c)
        return (c.n_input_tokens, c.n_output_tokens, c.n_cache_tokens), c.cost_usd, (c.metadata or {}).get("r2s_usage")


# ---------------------------------------------------------------- prices
import litellm  # noqa: E402
from harbor.agents.installed.codex import Codex  # noqa: E402
check("no price download at import", P.os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP") == "True")
check("pinned prices loaded", P.PRICE_TABLE and "gpt-6.3-astra" in litellm.model_cost, P.PRICE_TABLE)
pinned = json.loads(P.PRICES.read_text())["models"]
check("LiteLLM uses the pinned rates", all(litellm.model_cost[k]["output_cost_per_token"] == v["output_cost_per_token"]
                                            for k, v in pinned.items()))
codex = Codex(logs_dir=Path(tempfile.mkdtemp()), model_name="openai/gpt-6.3-astra")
c1 = codex._compute_cost_from_pricing(100_000, 1_000, 90_000, None)
p = pinned["gpt-6.3-astra"]
check("Harbor's own Codex pricing reads the pinned table", c1 is not None and abs(
    c1 - (10_000 * p["input_cost_per_token"] + 90_000 * p["cache_read_input_token_cost"] + 1_000 * p["output_cost_per_token"])) < 1e-9, c1)
c2 = codex._compute_cost_from_pricing(300_000, 1_000, 0, None)
check("a call over 272k tokens pays the long-context rate", c2 is not None and abs(
    c2 - (300_000 * p["input_cost_per_token_above_272k_tokens"] + 1_000 * p["output_cost_per_token_above_272k_tokens"])) < 1e-9, c2)
check("agy model name -> LiteLLM key", agents.litellm_price("gemini-4-carbon-high")[0] == "gemini/gemini-4-carbon",
      agents.litellm_price("gemini-4-carbon-high")[0])
check("xhigh level stripped too", agents.litellm_price("gemini-4-neon-xhigh")[0] == "gemini/gemini-4-neon")
check("OpenAI and Anthropic names unchanged", agents.litellm_price("openai/gpt-6.3-astra")[0] == "gpt-6.3-astra"
      and agents.litellm_price("claude-opus-5-5")[0] == "claude-opus-5-5")
check("unknown model: no price", agents.litellm_price("no-such-model-high") == (None, None))

# ---------------------------------------------------------------- Antigravity usage
N = "antigravity-stream.jsonl"
one = [step("c", 1, 1000, 100, 0, 60), step("c", 3, 200, 50, 1000, 40), result(1200, 150, 1000)]
tok, cost, note = agy_usage({N: one})
_, p = agents.litellm_price("gemini-4-carbon-high")
want = 1200 * p["input_cost_per_token"] + 1000 * p["cache_read_input_token_cost"] + 150 * p["output_cost_per_token"]
check("one log: input = input + cache reads", tok == (2200, 150, 1000), tok)
check("one log: priced (stock Harbor leaves it empty)", cost is not None and abs(cost - want) < 1e-12, cost)
check("price key and table recorded", note and note["price_key"] == "gemini/gemini-4-carbon" and "prices.json" in note["price_table"], note)
second = [step("c", 5, 300, 70, 2200, 10), result(300, 70, 2200)]
tok, _, _ = agy_usage({N + ".0": one, N: second})
check("resumed: both attempts counted, each step once", tok == (2200 + 2500, 220, 3200), tok)
tok, _, _ = agy_usage({N + ".0": one, N: one})
check("ended during the wait (current log = kept copy): not counted twice", tok == (2200, 150, 1000), tok)
restart = [step("c", 1, 300, 70, 2200), result(300 + 2200, 70, 2200)]       # a resumed process numbering steps from 1 again
tok, _, _ = agy_usage({N + ".0": one, N: restart})
check("a resumed process that renumbers its steps is still counted", tok == (2200 + 2500, 220, 3200), tok)
cumulative = [step("c", 5, 300, 70, 2200), result(2200 + 2500, 220, 3200)]   # a result line restating the whole conversation
tok, _, _ = agy_usage({N + ".0": one, N: cumulative})
check("a result total covering earlier attempts is not added again", tok == (4700, 220, 3200), tok)


# ---------------------------------------------------------------- leaderboard sums
def judged_trial(root, name, model, agent, scene, n_in, n_cache, n_out, cost, correct, scored, groups, scene_pass, hours=1.0,
                 effort="max", pending=False):
    d = root / name
    (d / "judge" / "codex-gpt-6.2-sol").mkdir(parents=True)
    res = {"trial_name": name, "started_at": "2026-12-17T00:00:00Z", "finished_at": f"2026-12-17T{int(hours):02d}:00:00Z",
           "agent_info": {"name": agent, "model_info": {"name": model}},
           "config": {"agent": {"model_name": model, "kwargs": {"reasoning_effort": effort} if effort else {}}},
           "agent_result": {"n_input_tokens": n_in, "n_cache_tokens": n_cache, "n_output_tokens": n_out, "cost_usd": cost}}
    (d / "harbor_trial.json").write_text(json.dumps({"result.json": res}))
    g = {f"g{i}": i < groups[0] for i in range(groups[1])}
    summary = {"measurements_scored": scored, "measurements_correct": correct, "groups": g, "groups_passed": groups[0],
               "scene_pass": scene_pass, "pending": ["q1"] if pending else []}
    meas = [{"id": "q1", "judge": {"usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50}}}]
    (d / "judge" / "codex-gpt-6.2-sol" / "scores.json").write_text(json.dumps(
        {"task": scene, "judge": {"agent": "codex", "model": "gpt-6.2-sol"}, "summary": summary, "measurements": meas}))
    return d


with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    ts = [judged_trial(root, "a1", "gpt-6.3-astra", "codex", "s1", 1000, 900, 10, 1.0, 2, 4, (1, 2), False),
          judged_trial(root, "a2", "gpt-6.3-astra", "codex", "s1", 2000, 1500, 20, 2.0, 4, 4, (2, 2), True, hours=3),
          judged_trial(root, "a3", "gpt-6.3-astra", "codex", "s2", 3000, 0, 30, 3.0, 1, 4, (0, 1), False),
          judged_trial(root, "a4", "gpt-6.3-astra", "codex", "s2", 4000, 0, 40, 4.0, 0, 4, (0, 1), False),
          judged_trial(root, "a5", "gpt-6.3-astra", "codex", "s2", 5000, 0, 50, 5.0, 0, 0, (0, 0), None, pending=True),
          judged_trial(root, "c1", "gemini-4-carbon-high", "antigravity-cli", "s1", 10000, 8000, 100, None, 1, 4, (0, 2), False,
                       effort=None)]
    trials = [lb.read_trial(t) for t in ts]
    rows = {r["model"]: r for r in lb.build_rows(trials)}
    a = rows["gpt-6.3-astra"]
    check("Tokens = input (cache reads included) + output, every trial", a["total_tokens"] == 15000 + 150, a["total_tokens"])
    check("Cost = sum of cost_usd, judge-pending trial included", a["total_cost_usd"] == 15.0, a["total_cost_usd"])
    check("accuracy only over judged trials", a["n_judged"] == 4 and a["n_trials"] == 5, (a["n_judged"], a["n_trials"]))
    check("measurement accuracy = mean of trial fractions", abs(a["measurement_accuracy"] - (0.5 + 1 + 0.25 + 0) / 4) < 1e-12)
    # Terminal-Bench's CI for binary scores, by hand: s1 p=1/2 k=2, s2 p=0 k=2 -> var = (0.25/1 + 0)/4
    _, ci = lb.mean_ci([t for t in trials if t["model"] == "gpt-6.3-astra"], "scene_score")
    check("CI = Terminal-Bench's formula on binary scores", abs(ci - 1.96 * (0.25 / 4) ** 0.5) < 1e-12, ci)
    check("avg trial time from Harbor's timestamps", a["avg_trial_duration_sec"] == 3600 * (1 + 3 + 1 + 1 + 1) / 5, a["avg_trial_duration_sec"])
    c = rows["gemini-4-carbon"]
    _, p = agents.litellm_price("gemini/gemini-4-carbon")
    want = 2000 * p["input_cost_per_token"] + 8000 * p["cache_read_input_token_cost"] + 100 * p["output_cost_per_token"]
    check("missing cost repriced from totals", c["repriced_trials"] == 1 and abs(c["total_cost_usd"] - round(want, 2)) < 1e-9,
          c["total_cost_usd"])
    check("agy level split into effort", c["effort"] == "high", c["effort"])
    check("no CI with one trial per scene", c["measurement_accuracy_ci95_half_width"] is None)
    check("judging reported apart", a["judge_total_tokens"] == 5 * 1050 and a["judge_cost_usd"] is not None, a["judge_total_tokens"])

print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
