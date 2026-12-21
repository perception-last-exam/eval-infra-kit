"""SaferDockerEnvironment keeps exec env (tokens, prompts) off command lines (2026-12-21 finding).

Harbor 0.27.0's _compose_exec turns env into `-e KEY=VALUE` arguments, which any user of a shared host can read in
/proc/<pid>/cmdline. Run with the r2s Harbor venv:  python tests/test_exec_env_off_argv.py
"""
import asyncio, os, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harbor.environments.docker.docker import DockerEnvironment
from r2s_harbor.docker_env import SaferDockerEnvironment

SECRET = "sk-ant-" + "oat01-NOT-A-REAL-TOKEN-0123456789"
PROMPT = "Recreate every object; it's \"quoted\" $HOME `x` \\ and\nmultiline"

class Box:
    """Stands in for the container: uploaded files land in a temp dir; commands run in bash with that dir as /tmp."""
    def __init__(self):
        self.root = Path(tempfile.mkdtemp()); self.calls = []
    def path(self, p): return self.root / p.lstrip("/").replace("/", "_")

def make(box):
    env = SaferDockerEnvironment.__new__(SaferDockerEnvironment)
    async def fake_compose_exec(self, command, *, service, cwd, env, timeout_sec, user):
        box.calls.append({"command": command, "env": env, "user": user})
        argv_env = " ".join(f"-e {k}={v}" for k, v in (env or {}).items())
        cmd = command.replace("/tmp/.r2s-exec-env-", str(box.root) + "/tmp_.r2s-exec-env-")
        p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env={**os.environ, **(env or {})})
        from harbor.environments.base import ExecResult
        return ExecResult(stdout=p.stdout, stderr=p.stderr, return_code=p.returncode)
    async def fake_upload(self, src, dst):
        box.calls.append({"upload": dst, "content": Path(src).read_text()})
        box.path(dst).write_text(Path(src).read_text())
    DockerEnvironment._compose_exec = fake_compose_exec
    SaferDockerEnvironment.upload_file = fake_upload
    return env

def run(coro): return asyncio.run(coro)

def test_env_never_in_exec_args():
    box = Box(); e = make(box)
    r = run(e._compose_exec('printf "%s|%s" "$CLAUDE_CODE_OAUTH_TOKEN" "$P"', service="main", cwd=None,
                            env={"CLAUDE_CODE_OAUTH_TOKEN": SECRET, "P": PROMPT}, timeout_sec=10, user="root"))
    assert r.return_code == 0, r.stderr
    assert r.stdout == f"{SECRET}|{PROMPT}", repr(r.stdout)
    for c in box.calls:
        if "command" in c:
            assert c["env"] is None, c
            assert SECRET not in c["command"] and "NOT-A-REAL" not in c["command"], c["command"]
    leftovers = list(box.root.glob("tmp_.r2s-exec-env-*"))
    assert not leftovers, f"env file not deleted: {leftovers}"
    print("ok  env reaches the command, never the exec arguments, file deleted")

def test_non_root_user_gets_chown():
    box = Box(); e = make(box)
    run(e._compose_exec("true", service="main", cwd=None, env={"A": "1"}, timeout_sec=10, user="agent"))
    prep = [c for c in box.calls if "command" in c][0]
    assert prep["user"] == "root" and "chown agent" in prep["command"], prep
    print("ok  non-root exec user: file chowned to it by root")

def test_no_env_and_sidecars_untouched():
    box = Box(); e = make(box)
    run(e._compose_exec("echo hi", service="main", cwd=None, env=None, timeout_sec=10, user=None))
    run(e._compose_exec("echo hi", service="sidecar", cwd=None, env={"X": "y"}, timeout_sec=10, user=None))
    assert [c["command"] for c in box.calls] == ["echo hi", "echo hi"] and not any("upload" in c for c in box.calls)
    print("ok  no env, or a sidecar: passed through unchanged")

def test_exit_code_kept():
    box = Box(); e = make(box)
    r = run(e._compose_exec("exit 7", service="main", cwd=None, env={"A": "1"}, timeout_sec=10, user=None))
    assert r.return_code == 7, r.return_code
    print("ok  the command's exit code is kept")

if __name__ == "__main__":
    for f in [test_env_never_in_exec_args, test_non_root_user_gets_chown, test_no_env_and_sidecars_untouched, test_exit_code_kept]:
        f()
    print("4/4 passed")
