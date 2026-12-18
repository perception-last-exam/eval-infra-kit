"""Unit test of AntigravityLogin and LimitWaitCodex moving the prompt off the agent's command line (cat-corner Carbon,
2026-12-18: the model's `pkill -9 -f "blender --background"` matched agy's own argv, which held the whole
instruction, and killed the agent; Codex had the same exposure). Runs Harbor's real AntigravityCli.run and
Codex.run against a fake environment and checks that no command contains the prompt, that the prompt arrives in an
uploaded file read on stdin, and that the resume prompt (CONTINUE_STOP) is moved the same way.

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_prompt_off_argv.py
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harbor.agents.installed.antigravity_cli import AntigravityCli  # noqa: E402
from harbor.agents.installed.codex import Codex  # noqa: E402
from r2s_harbor import agents  # noqa: E402

INSTR = "Use headless Blender: `blender --background --python script.py`. Don't break on 'quotes' or \"these\"."
results = []


class FakeEnv:
    def __init__(self):
        self.cmds, self.files = [], {}
        self.default_user = None

    async def exec(self, command, user=None, env=None, cwd=None, timeout_sec=None, **kw):
        self.cmds.append(command)
        out = "\nCODEX_RUNTIME_ID 0 0\n" if "CODEX_RUNTIME_ID" in command else ""   # Codex.run asks for the agent's uid/gid
        return SimpleNamespace(stdout=out, stderr="", return_code=0)

    async def upload_file(self, src, dst):
        self.files[dst] = Path(src).read_text()


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f": {detail}"))


def check_agent(label, a, base_run, marker, body):
    env = FakeEnv()
    for text in (INSTR, agents.CONTINUE_STOP):
        a._instruction = INSTR
        env.cmds.clear(); env.files.clear()
        try:
            asyncio.run(base_run(a, text, env, SimpleNamespace()))
        except Exception as e:  # noqa: BLE001 - Harbor's own log parsing may fail on the fake env
            if "refusing" in str(e):
                raise
        runs = [c for c in env.cmds if marker in c]
        tag = f"{label}, " + ("instruction" if text is INSTR else "resume prompt")
        check(f"{tag}: one agent command", len(runs) == 1, runs)
        if not runs:
            continue
        c = runs[0]
        check(f"{tag}: not on any command line", all(text not in x and "blender --background" not in x for x in env.cmds), c[:300])
        check(f"{tag}: stdin from the prompt file", f"<{agents.PROMPT_FILE}" in c and "</dev/null" not in c, c)
        check(f"{tag}: file holds the exact text", env.files.get(agents.PROMPT_FILE) == body(text), env.files.get(agents.PROMPT_FILE, "")[:200])
        yield c


def main():
    with tempfile.TemporaryDirectory() as d:
        a = agents.AntigravityLogin(logs_dir=Path(d), model_name="gemini-4-carbon-high")
        for c in check_agent("agy", a, AntigravityCli.run, "agy --dangerously-skip-permissions",
                             lambda t: json.dumps({"event": "user", "message": {"role": "user", "content": t}}) + "\n"):
            check("agy: --input-format stream-json, no --prompt", "--input-format stream-json" in c and "--prompt" not in c, c[:300])
    with tempfile.TemporaryDirectory() as d:
        a = agents.LimitWaitCodex(logs_dir=Path(d), model_name="openai/gpt-6.3-astra")
        for c in check_agent("codex", a, Codex.run, "codex exec", lambda t: t):
            check("codex: prompt argument is -", " -- - " in c, c[:300])

        a._instruction = INSTR
        try:
            asyncio.run(agents._prompt_off_argv(a, FakeEnv(), "codex exec -- 'something else' </dev/null", "-- ", "-- - ", str))
            check("unknown prompt is refused", False, "ran")
        except RuntimeError:
            check("unknown prompt is refused", True)
    print(f"{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
