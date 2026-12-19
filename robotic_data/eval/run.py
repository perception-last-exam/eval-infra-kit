"""Lets a coding agent build the scene in a Harbor sandbox, then scores it.

    python eval/run.py --engine mujoco --agent codex --model gpt-6.3-astra [--minutes 30] [--effort max]

Codex uses OPENAI_API_KEY, else this machine's `codex login`, copied without its refresh token so that the sandbox cannot
renew or end that login. Claude Code uses ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN.
"""
import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from score import SCENES, score

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
VIDEO = ROOT / "data" / "input" / "input.mp4"                   # the only file of data/ an agent gets
KIT = ROOT.parent / "harbor"                                    # this repository's additions to Harbor
VERSIONS = {"codex": "0.173.0", "claude-code": "2.1.351"}       # as in the Dockerfiles
HOSTS = {"codex": ["api.openai.com", "chatgpt.com", "auth.openai.com"], "claude-code": ["api.anthropic.com"]}


def replace(path, old, new):
    text = path.read_text()
    if old not in text:
        raise SystemExit(f"{path} does not contain {old!r}")
    path.write_text(text.replace(old, new))


def make_task(engine, minutes, folder):
    """The task in eval/harbor/ with the video and the time limit filled in."""
    shutil.copytree(HERE / "harbor" / engine, folder)
    shutil.copy(VIDEO, folder / "environment" / "input.mp4")
    replace(folder / "instruction.md", "You have 30 minutes", f"You have {minutes} minutes")
    replace(folder / "task.toml", "timeout_sec = 1800\nuser", f"timeout_sec = {minutes * 60}\nuser")
    return folder


def codex_login(folder):
    """A private copy (mode 600) of this machine's Codex login without the refresh token."""
    login = json.loads((Path.home() / ".codex" / "auth.json").read_text())
    login["tokens"]["refresh_token"] = ""
    handle, path = tempfile.mkstemp(dir=folder, suffix=".json")
    with os.fdopen(handle, "w") as f:
        json.dump(login, f)
    return path


async def run_agent(task, folder, args):
    sys.path.insert(0, str(KIT))
    from harbor.models.trial import config as C
    from harbor.trial.trial import Trial
    trial = await Trial.create(C.TrialConfig(                   # (the trial's name is also the Docker project: it must be unique)
        task=C.TaskConfig(path=task), trial_name=f"{args.engine}-{folder.name}", trials_dir=folder / "harbor",
        environment=C.EnvironmentConfig(import_path="r2s_harbor.docker_env:SaferDockerEnvironment"),
        agent=C.AgentConfig(name=args.agent, model_name=args.model, extra_allowed_hosts=HOSTS[args.agent],
                            kwargs=dict(version=VERSIONS[args.agent], reasoning_effort=args.effort, disable_web_search=True))))
    return await trial.run()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--engine", choices=SCENES, default="mujoco")
    parser.add_argument("--agent", choices=VERSIONS, default="codex")
    parser.add_argument("--model", required=True)
    parser.add_argument("--minutes", type=int, default=30)
    parser.add_argument("--effort", default="max")
    args = parser.parse_args()
    os.environ.setdefault("HARBOR_TELEMETRY", "off")
    folder = ROOT / "runs" / args.engine / f"{args.model.replace('/', '-')}-{time.strftime('%m%d-%H%M%S')}"
    task, started = make_task(args.engine, args.minutes, folder / "task"), time.time()
    with tempfile.TemporaryDirectory() as private:
        if args.agent == "codex" and not os.environ.get("OPENAI_API_KEY"):
            os.environ["CODEX_AUTH_JSON_PATH"] = codex_login(private)
        result = asyncio.run(run_agent(task, folder, args))
    usage, problem = result.agent_result, result.exception_info
    run = dict(vars(args), wall_s=round(time.time() - started), stopped_by=problem.exception_type if problem else None,
               **{k: getattr(usage, k, None) for k in ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd")})
    (folder / "run.json").write_text(json.dumps(run, indent=1))
    print(json.dumps(run, indent=1))
    built = folder / "harbor" / f"{args.engine}-{folder.name}" / "artifacts" / "work" / "output"
    if not built.is_dir() or not any(built.iterdir()):
        raise SystemExit(f"the agent left no output; see {folder / 'harbor'}")
    shutil.copytree(built, folder / "output")
    report = score(folder / "output", args.engine, folder / "report")
    print(json.dumps({k: report[k] for k in ("error", "score", "correct")}, indent=1), f"\n{folder / 'report' / 'report.md'}")


if __name__ == "__main__":
    main()
