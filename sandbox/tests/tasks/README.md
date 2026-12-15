# Test tasks

Fixtures for the test suites. They test the sandbox, not models; none of them is an evaluation task.

| Task | Used by | What it is |
|---|---|---|
| `hello` | `run_robustness.py` | Write one file and the Python version. The smallest real agent run |
| `_probe` | `run_robustness.py` | Runs a scripted probe (`../probes/*.sh`) in place of an agent: isolation, limits, cheating outputs |
| `smoke-table` | `run_agents.py`, `run_robustness.py` | A table built in Blender from a written spec, with 8 judge questions and exact ground truth. The reference solution scores 13 of 13 |
| `det-kitchen` | `test_deterministic_eval.py` | A synthetic kitchen for the deterministic measuring checks (13 invariants) |
| `real-video` | `replay_all.py` | The skeleton (verifier, limits) used to replay stored reconstructions through the format check |
| `agy-preflight`, `agy-webtools-check` | by hand | Antigravity checks: that its CLI starts in the container, and that its web tools are refused |
