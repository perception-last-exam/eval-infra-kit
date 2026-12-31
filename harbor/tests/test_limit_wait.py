"""Unit tests for r2s_harbor.agents._LimitWait (no model, no container): a usage limit is waited out and the same
session resumed; other errors pass through; the working-time budget stops a run.

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_limit_wait.py
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import r2s_harbor.agents as A  # noqa: E402


class Res:
    def __init__(self, out=""):
        self.stdout, self.stderr, self.return_code = out, "", 0


class FakeEnv:
    def __init__(self):
        self.log = ""
        self.cmds = []

    async def exec(self, cmd, user=None, **kw):
        self.cmds.append(cmd)
        return Res(self.log if "tail -c" in cmd else "")


class Logger:
    def warning(self, *a):
        pass


def make(script):
    """A fake agent whose run() follows `script`: each item is "ok", "limit:<log text>", "boom" or "sleep:<s>"."""
    class Base:
        def __init__(self):
            self.calls, self._resume = [], False

        async def run(self, instruction, environment, context):
            step = script[len(self.calls)]
            self.calls.append((instruction, self._resume))
            if step.startswith("limit:"):
                environment.log = step[6:]
                raise RuntimeError("Command failed (exit 1)")
            environment.log = "done"
            if step == "boom":
                raise ValueError("some other failure")
            if step.startswith("sleep:"):
                await asyncio.sleep(float(step[6:]))

    class Agent(A._LimitWait, Base):
        LOG_NAMES = ("x.txt",)
        reset_parser = staticmethod(A.claude_reset)
        LIMIT_RE = A.LimitWaitClaudeCode.LIMIT_RE

    a = Agent()
    a.logger = Logger()
    a.logs_dir = tempfile.mkdtemp()
    a.environment_logs_dir = PurePosixPath("/logs/agent")
    return a


async def no_sleep(s):
    no_sleep.waited.append(s)


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def t_limit_then_resume():
    soon = (datetime.now() + timedelta(minutes=10)).strftime("%-I:%M%p").lower()
    a = make([f"limit:You've hit your 5-hour limit · resets {soon}", "ok"])
    env = FakeEnv()
    real = A.asyncio.sleep
    no_sleep.waited = []
    A.asyncio.sleep = no_sleep
    try:
        run(a.run("TASK", env, None))
    finally:
        A.asyncio.sleep = real
    assert a.calls[0] == ("TASK", False), a.calls
    assert a.calls[1][0] == A.CONTINUE_STOP and a.calls[1][1] is True, a.calls
    assert 60 <= no_sleep.waited[0] <= 15 * 60, no_sleep.waited
    assert any("x.txt.0" in c for c in env.cmds), "earlier log kept"
    rows = (Path(a.logs_dir) / "limit-waits.jsonl").read_text()
    assert '"wait_s"' in rows


def t_other_error_passes_through():
    a = make(["boom"])
    try:
        run(a.run("TASK", FakeEnv(), None))
    except ValueError:
        return
    raise AssertionError("error swallowed")


def t_weekly_limit_waits_days():
    day = datetime.now() + timedelta(days=3)          # a fixed date stops being "days away" once it comes
    a = make([f"limit:You've hit your Fable limit · resets {day:%b} {day.day}, 2am (America/Los_Angeles)", "ok"])
    real = A.asyncio.sleep
    no_sleep.waited = []
    A.asyncio.sleep = no_sleep
    try:
        run(a.run("TASK", FakeEnv(), None))
    finally:
        A.asyncio.sleep = real
    assert no_sleep.waited[0] > 86400, no_sleep.waited


def t_budget_stops_run():
    os.environ["R2S_HARBOR_ACTIVE_S"] = "1"
    a = make(["sleep:5"])
    try:
        run(a.run("TASK", FakeEnv(), None))
    except asyncio.TimeoutError:
        return
    finally:
        os.environ.pop("R2S_HARBOR_ACTIVE_S", None)
    raise AssertionError("budget not enforced")


def t_codex_message():
    a = A.LimitWaitCodex.LIMIT_RE
    assert a.search("You've hit your usage limit. Upgrade to Pro ... or try again at 3:05 PM.")
    assert not a.search("rate limit exceeded, retrying in 2s")


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("t_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:                     # noqa: BLE001
                failed += 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    sys.exit(1 if failed else 0)
