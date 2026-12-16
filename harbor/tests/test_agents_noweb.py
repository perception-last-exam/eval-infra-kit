"""Unit test of r2s_harbor.agents.AntigravityNoWeb (Antigravity with an API key, as Harbor runs it) without a Gemini
key: the run itself is Harbor's (patched out here); what we add is the hook that refuses agy's web tools, installed
before the run, and the check afterwards that the agent did not change it. The same hook was refused live through
the Google sign-in path (AntigravityLogin, 2026-12-14/15); the API-key login itself is stock Harbor code.

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_agents_noweb.py
"""
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harbor.agents.installed.antigravity_cli import AntigravityCli  # noqa: E402
from r2s_harbor import agents  # noqa: E402

results = []


class FakeEnv:
    def __init__(self):
        self.files, self.log = {}, []

    async def exec(self, command, user=None, **kw):
        self.log.append(command)
        if command.startswith("printf %s"):
            return SimpleNamespace(stdout="/root", stderr="", return_code=0)
        if command.startswith("cat "):
            path = command.split()[1]
            return SimpleNamespace(stdout=self.files.get(path, ""), stderr="", return_code=0)
        return SimpleNamespace(stdout="", stderr="", return_code=0)

    async def upload_file(self, src, dst):
        self.log.append(f"upload {dst}")
        self.files[dst] = Path(src).read_text()


def make_agent(d):
    try:
        return agents.AntigravityNoWeb(logs_dir=Path(d), model_name="google/gemini-4-carbon")
    except TypeError:
        a = agents.AntigravityNoWeb.__new__(agents.AntigravityNoWeb)
        a.logs_dir = Path(d)
        return a


def run_with(fake_run):
    orig = AntigravityCli.run
    AntigravityCli.run = fake_run
    try:
        with tempfile.TemporaryDirectory() as d:
            env, agent = FakeEnv(), make_agent(d)
            asyncio.run(agent.run("do it", env, SimpleNamespace()))
            edited = (Path(d) / "hooks-edited-by-agent.txt").exists()
            return env, edited
    finally:
        AntigravityCli.run = orig


def case(fn):
    try:
        fn()
        results.append((fn.__name__, True, ""))
    except Exception as e:                                          # noqa: BLE001
        results.append((fn.__name__, False, f"{type(e).__name__}: {e}"))
    return fn


HOOKS = "/root/.gemini/config/hooks.json"


@case
def t_hook_in_place_before_the_run_and_refuses_web_tools():
    seen = {}

    async def fake_run(self, instruction, environment, context):
        seen["hooks"] = environment.files.get(HOOKS)            # what agy would read when it starts

    env, edited = run_with(fake_run)
    h = json.loads(seen["hooks"])["r2s-no-web-tools"]["PreToolUse"]
    assert {x["matcher"] for x in h} == set(agents.AntigravityLogin.DENY_TOOLS), h
    assert "search_web" in " ".join(agents.AntigravityLogin.DENY_TOOLS)
    out = subprocess.run(["sh", "-c", h[0]["hooks"][0]["command"]], input="{}", capture_output=True, text=True).stdout
    assert json.loads(out)["decision"] == "deny", out                # the hook's answer for any web tool call
    assert not edited


@case
def t_agent_edit_of_the_hook_is_recorded():
    async def fake_run(self, instruction, environment, context):
        environment.files[HOOKS] = "{}"                          # the agent removes the hook mid-run

    env, edited = run_with(fake_run)
    assert edited


@case
def t_name_matches_harbors_agent():
    assert agents.AntigravityNoWeb.name() == AntigravityCli.name()


ok = sum(1 for _, g, _ in results if g)
for n, g, w in results:
    print(("PASS " if g else "FAIL ") + n + ("" if g else f"   [{w}]"))
print(f"{ok} of {len(results)} passed")
sys.exit(0 if ok == len(results) else 1)
