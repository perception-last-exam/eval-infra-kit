"""Unit test of AntigravityLogin moving the instruction off agy's command line (cat-corner Carbon, 2026-12-18: the
model's `pkill -9 -f "blender --background"` matched agy's own argv, which held the whole instruction, and killed
the agent). Runs Harbor's real AntigravityCli.run against a fake environment and checks that no command it sends
contains the instruction, that the instruction arrives in an uploaded stream-json file read on stdin, and that the
resume prompt (CONTINUE_STOP) is moved the same way.

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_agy_prompt_stdin.py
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
from r2s_harbor import agents  # noqa: E402

INSTR = "Use headless Blender: `blender --background --python script.py`. Don't break on 'quotes' or \"these\"."
results = []


class FakeEnv:
    def __init__(self):
        self.cmds, self.files = [], {}

    async def exec(self, command, user=None, env=None, cwd=None, timeout_sec=None, **kw):
        self.cmds.append(command)
        return SimpleNamespace(stdout="", stderr="", return_code=0)

    async def upload_file(self, src, dst):
        self.files[dst] = Path(src).read_text()


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f": {detail}"))


def main():
    with tempfile.TemporaryDirectory() as d:
        a = agents.AntigravityLogin(logs_dir=Path(d), model_name="gemini-4-carbon-high")
        env = FakeEnv()
        for text in (INSTR, agents.CONTINUE_STOP):
            a._instruction = INSTR
            env.cmds.clear(); env.files.clear()
            try:
                asyncio.run(AntigravityCli.run(a, text, env, SimpleNamespace()))
            except Exception as e:  # noqa: BLE001 - Harbor's trajectory parsing may fail on the fake env
                if "refusing" in str(e):
                    raise
            runs = [c for c in env.cmds if "agy --dangerously-skip-permissions" in c]
            tag = "instruction" if text is INSTR else "resume prompt"
            check(f"{tag}: one agy command", len(runs) == 1, runs)
            if not runs:
                continue
            c = runs[0]
            check(f"{tag}: not on any command line", all(text not in x and "blender --background" not in x for x in env.cmds), c[:300])
            check(f"{tag}: no --prompt flag", "--prompt" not in c, c[:300])
            check(f"{tag}: stdin from the prompt file", f"<{a.PROMPT_FILE}" in c and "</dev/null" not in c and "--input-format stream-json" in c, c)
            msg = json.loads(env.files.get(a.PROMPT_FILE, "{}"))
            check(f"{tag}: file holds the exact text", msg == {"event": "user", "message": {"role": "user", "content": text}}, msg)

        a._instruction = INSTR
        try:
            asyncio.run(a._prompt_via_stdin(env, "agy --prompt='something else' </dev/null"))
            check("unknown prompt is refused", False, "ran")
        except RuntimeError:
            check("unknown prompt is refused", True)
    print(f"{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
