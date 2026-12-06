"""Agent adapters: how each agent CLI is mounted, authenticated, launched, resumed and read.

The CLIs are run as shipped, with their own permission system on (Codex workspace-write, Claude Code
auto mode). Nothing here bypasses an agent's sandbox or approvals by default. The one exception is an
explicit opt-in, `--agent-cfg '{"inner_sandbox": false}'` for Codex, for hosts where bubblewrap cannot
create user namespaces (kernel.apparmor_restrict_unprivileged_userns=1): Codex then runs its commands
without its own sandbox, contained only by the container (no host files, egress allow-list, limits).
The choice is recorded in trial.json.
"""
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

from .backends import Mount, sha256_file

METER_URL = "http://127.0.0.1:3129"          # in-container relay to the host-side meter (r2s/meter.py)
METER_PLACEHOLDER = "r2s-metered-no-key-here"    # what the agent sees instead of a key on metered runs

CONTINUE_LIMIT = ("Your previous turn was cut off by a usage limit before you finished. Continue the task from where "
                  "you stopped and complete everything the original instructions ask for.")
CONTINUE_STOP = ("The previous process stopped before the task was finished. Continue the original task in this same "
                 "session and complete everything the original instructions ask for.")

SECRET_PATTERNS = [r"sk-ant-[A-Za-z0-9_\-]{20,}", r"sk-proj-[A-Za-z0-9_\-]{20,}", r"sk-[A-Za-z0-9]{40,}",
                   r"eyJ[A-Za-z0-9_\-]{20,}\.eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}", r"\"refresh_token\"\s*:\s*\"[^\"]{10,}"]


# ---------- usage-limit parsing (same rules as the round-2 drivers) ----------

def _bare_time(s, now=None):
    now = now or datetime.now()
    s = s.strip().lower().replace(" ", "")
    fmt = "%I:%M%p" if ":" in s else "%I%p"
    t = datetime.strptime(s, fmt).time()
    dt = datetime.combine(now.date(), t)
    return dt + timedelta(days=1) if dt < now - timedelta(minutes=5) else dt


def codex_reset(text, now=None):
    now = now or datetime.now()
    full = list(re.finditer(r"try again at ([A-Z][a-z]{2} \d{1,2})(?:st|nd|rd|th)?, (\d{4}) (\d{1,2}:\d{2} [AP]M)", text))
    bare = list(re.finditer(r"try again at (\d{1,2}:\d{2} [AP]M)", text))
    rel = re.search(r"try again in (?:(\d+) ?h(?:ours?)?)? ?(?:(\d+) ?m(?:in(?:ute)?s?)?)? ?(?:(\d+) ?s(?:ec(?:ond)?s?)?)?", text)
    try:
        if full and (not bare or full[-1].start() >= bare[-1].start()):
            m = full[-1]
            return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%b %d %Y %I:%M %p")
        if bare:
            return _bare_time(bare[-1].group(1), now)
        if rel and any(rel.groups()):
            h, m_, s = (int(x) if x else 0 for x in rel.groups())
            return now + timedelta(hours=h, minutes=m_, seconds=s)
    except ValueError:
        pass
    return now + timedelta(minutes=30)


def claude_reset(text, now=None):
    now = now or datetime.now()
    m = re.search(r"limit reached\|(\d{10})", text)
    if m:
        return datetime.fromtimestamp(int(m.group(1)))
    m = re.search(r"resets (?:at )?(\d{1,2}(?::\d{2})?\s?[ap]m)", text, re.I)
    if m:
        try:
            return _bare_time(m.group(1), now)
        except ValueError:
            pass
    return now + timedelta(minutes=30)


def count_secrets(paths):
    """Count token-like strings in text files. Never returns the strings."""
    n = 0
    for p in paths:
        try:
            if p.stat().st_size > 200 << 20:
                continue
            text = p.read_text(errors="replace")
        except OSError:
            continue
        for pat in SECRET_PATTERNS:
            n += sum(1 for m in re.finditer(pat, text) if not _signed_cache(m.group(0)))
    return n


def _signed_cache(s):
    """Claude Code keeps server-signed caches (e.g. policy-limits.json.signature.json): a JWS of type
    cc-signed-cache+jws that states the account's plan and limits. It cannot authenticate anything, so it
    is not counted as a secret. Every other JWT still is."""
    if not s.startswith("eyJ"):
        return False
    try:
        import base64
        h = s.split(".")[0]
        head = json.loads(base64.urlsafe_b64decode(h + "=" * (-len(h) % 4)))
        return head.get("typ") == "cc-signed-cache+jws"
    except (ValueError, UnicodeDecodeError):
        return False


def _tail(path, n=20000):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


class Agent:
    name = "agent"
    own_sandbox = False
    metered = False             # set by the runner: model calls go through the host meter, no key in the container
    limit_reset = staticmethod(codex_reset)

    def __init__(self, cfg):
        self.cfg = cfg            # model, effort, auth, plus agent-specific keys
        self.session = None

    # --- what the runner needs ---
    def version(self):
        return "unknown"

    def mounts(self):
        return []

    def allow_hosts(self):
        return []

    def prepare(self, state_dir):
        """Write per-trial config and credentials under state_dir. Returns env for the container."""
        return {}

    def cleanup(self, state_dir):
        """Remove credentials from the trial folder. Returns notes for the record."""
        return {}

    def command(self, prompt, resume, message=None):
        raise NotImplementedError

    def outcome(self, rc, stdout_path, stderr_path):
        """Classify one attempt: ok | usage_limit | flake | error."""
        return {"status": "ok" if rc == 0 else "error"}

    def usage(self, stdout_paths):
        return {}

    def meter_upstream(self):
        """(provider, key, extra headers) for the host meter on an API-key run, or None if not supported."""
        return None


class Codex(Agent):
    name = "codex"
    @property
    def own_sandbox(self):
        """True: Codex runs its commands under bubblewrap, and the back end must let that nest."""
        return bool(self.cfg.get("inner_sandbox", True))
    limit_reset = staticmethod(codex_reset)
    HOME = "/opt/state/codex"

    def _release(self):
        exe = Path(self.cfg.get("binary") or shutil.which("codex") or "").resolve()
        return exe.parent.parent if exe.name == "codex" and exe.parent.name == "bin" else exe.parent

    def version(self):
        try:
            return json.loads((self._release() / "codex-package.json").read_text()).get("version", "unknown")
        except (OSError, ValueError):
            return self._release().name

    def mounts(self):
        return [Mount(str(self._release()), "/opt/agents/codex", ro=True)]

    def allow_hosts(self):
        if self.metered:
            return []                  # the meter is the only route to the model
        return ["chatgpt.com", ".chatgpt.com", "api.openai.com", "auth.openai.com"]

    def _api_key(self):
        key = os.environ.get(self.cfg.get("api_key_env", "OPENAI_API_KEY"), "")
        if not key:
            raise RuntimeError("no API key in the environment for Codex")
        return key

    def meter_upstream(self):
        return "openai", self._api_key(), {}

    def prepare(self, state_dir):
        home = Path(state_dir) / "codex"
        home.mkdir(parents=True, exist_ok=True)
        if not (home / "config.toml").exists():
            (home / "config.toml").write_text(
                f'model = "{self.cfg["model"]}"\n'
                f'model_reasoning_effort = "{self.cfg.get("effort", "low")}"\n'
                'approval_policy = "never"\n'
                f'sandbox_mode = "{"workspace-write" if self.own_sandbox else "danger-full-access"}"\n'
                # Provider-side web search runs on OpenAI's servers through an allowed host, so the egress
                # proxy would never see it. Off unless a task explicitly asks for it.
                f'web_search = "{self.cfg.get("web_search", "disabled")}"\n'
                'check_for_update_on_startup = false\n'   # no background call to github.com; versions are pinned by mount
                # metered runs: model calls go to the in-container relay and on to the host meter (top-level key)
                + ('model_provider = "r2s"\n' if self.metered else '')
                + '\n[sandbox_workspace_write]\n'
                'network_access = true\n'
                'writable_roots = ["/home/agent"]\n'
                # plugins sync from github.com in the background; an eval run has no use for them
                + '\n[features]\nplugins = false\nremote_plugin = false\n'
                + (f'\n[model_providers.r2s]\nname = "r2s meter"\nbase_url = "{METER_URL}/v1"\nenv_key = "R2S_MODEL_KEY"\n'
                   'wire_api = "responses"\nsupports_websockets = false\n' if self.metered else ''))
        env = {"CODEX_HOME": self.HOME, "PATH_PREPEND": "/opt/agents/codex/bin:/opt/agents/codex/codex-path"}
        if self.cfg.get("auth", "subscription") == "subscription":
            src = Path(self.cfg.get("auth_file") or Path.home() / ".codex" / "auth.json")
            if not src.exists():
                raise RuntimeError("no Codex login found; run `codex login` on the host")
            age_days = (time.time() - src.stat().st_mtime) / 86400
            if age_days > float(self.cfg.get("max_login_age_days", 7.5)):
                raise RuntimeError(f"the Codex login is {age_days:.1f} days old and would be refreshed inside the "
                                   "container; run any `codex` command on the host first so the host refreshes it")
            dst = home / "auth.json"
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o600)
            self._auth = {"src": str(src), "sha": sha256_file(src), "src_mtime": src.stat().st_mtime}
        elif self.metered:
            self._api_key()                           # fail early if the host has no key for the meter
            env["R2S_MODEL_KEY"] = METER_PLACEHOLDER  # the meter swaps in the real key outside the container
        else:
            env["CODEX_API_KEY"] = self._api_key()
        return env

    def cleanup(self, state_dir):
        note = {}
        dst = Path(state_dir) / "codex" / "auth.json"
        a = getattr(self, "_auth", None)
        if dst.exists() and a:
            src = Path(a["src"])
            if sha256_file(dst) != a["sha"]:
                # The CLI refreshed the login inside the container. Hand the new tokens back to the host
                # unless the host copy changed too.
                if src.exists() and sha256_file(src) == a["sha"]:
                    shutil.copyfile(src, str(src) + ".r2s-bak")
                    os.chmod(str(src) + ".r2s-bak", 0o600)
                    tmp = str(src) + ".r2s-new"
                    shutil.copyfile(dst, tmp)
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, src)
                    note["login_refreshed"] = "copied back to the host"
                else:
                    note["login_refreshed"] = "CONFLICT: host login also changed; host copy kept"
        for leftover in (dst,):
            try:
                leftover.unlink()
            except FileNotFoundError:
                pass
        return note

    def command(self, prompt, resume, message=None):
        exe = "/opt/agents/codex/bin/codex"
        if resume:
            target = [self.session] if self.session else ["--last"]
            return [exe, "exec", "resume", "--json", "--skip-git-repo-check", *target, message or CONTINUE_STOP]
        return [exe, "exec", "--json", "--skip-git-repo-check", "-C", "/work", prompt]

    def _events(self, path):
        try:
            with open(path, errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            yield json.loads(line)
                        except ValueError:
                            continue
        except OSError:
            return

    def outcome(self, rc, stdout_path, stderr_path):
        for e in self._events(stdout_path):
            if e.get("type") == "thread.started" and e.get("thread_id"):
                self.session = e["thread_id"]
        text = _tail(stdout_path) + _tail(stderr_path)
        flakes = len(re.findall(r"setting up uid map: Permission denied|bwrap: .*Operation not permitted", text))
        if "usage limit" in text.lower():
            return {"status": "usage_limit", "reset": self.limit_reset(text), "sandbox_flakes": flakes}
        if rc == 0:
            return {"status": "ok", "sandbox_flakes": flakes}
        if re.search(r"stream disconnected|error sending request|connection (reset|closed)|timed out|5\d\d (Internal|Bad Gateway|Service)", text, re.I):
            return {"status": "flake", "sandbox_flakes": flakes}
        return {"status": "error", "sandbox_flakes": flakes}

    def usage(self, stdout_paths):
        tot = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "turns": 0, "commands": 0}
        for p in stdout_paths:
            for e in self._events(p):
                if e.get("type") == "turn.completed":
                    u = e.get("usage") or {}
                    for k in ("input_tokens", "cached_input_tokens", "output_tokens"):
                        tot[k] += int(u.get(k) or 0)
                    tot["turns"] += 1
                elif e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "command_execution":
                    tot["commands"] += 1
        return tot


class ClaudeCode(Agent):
    name = "claude-code"
    limit_reset = staticmethod(claude_reset)
    HOME = "/opt/state/claude"

    def _exe(self):
        return Path(self.cfg.get("binary") or shutil.which("claude") or "").resolve()

    def version(self):
        return self._exe().name

    def mounts(self):
        return [Mount(str(self._exe()), "/opt/agents/claude/claude", ro=True)]

    def allow_hosts(self):
        return [] if self.metered else ["api.anthropic.com"]

    def _api_key(self):
        for name in (self.cfg.get("api_key_env"), "ANTHROPIC_API_KEY", "CLAUDE_API_KEY"):
            if name and os.environ.get(name):
                return os.environ[name]
        raise RuntimeError("no API key in the environment for Claude Code")

    def _workspace(self):
        return self.cfg.get("workspace_id") or os.environ.get("ANTHROPIC_WORKSPACE_ID", "")

    def meter_upstream(self):
        wid = self._workspace()
        return "anthropic", self._api_key(), ({"anthropic-workspace-id": wid} if wid else {})

    def prepare(self, state_dir):
        home = Path(state_dir) / "claude"
        home.mkdir(parents=True, exist_ok=True)
        env = {"CLAUDE_CONFIG_DIR": self.HOME, "PATH_PREPEND": "/opt/agents/claude",
               "DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1",
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        mode = self.cfg.get("auth", "subscription")
        if mode == "subscription":
            # A long-lived token from `claude setup-token`. The host login file is never copied: its
            # refresh token rotates, and a copy that refreshes would log the host sessions out.
            tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
            f = Path(self.cfg.get("token_file") or Path.home() / ".config" / "r2s" / "claude_oauth_token")
            if not tok and f.exists():
                tok = f.read_text().strip()
            if not tok:
                raise RuntimeError("no Claude Code subscription token; run `claude setup-token` and put the token in "
                                   f"{f} (mode 600) or CLAUDE_CODE_OAUTH_TOKEN, or use --auth api-key")
            env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
        elif self.metered:
            self._api_key()                           # fail early if the host has no key for the meter
            env["ANTHROPIC_API_KEY"] = METER_PLACEHOLDER
            env["ANTHROPIC_BASE_URL"] = METER_URL     # the meter adds the real key and the workspace header
        else:
            env["ANTHROPIC_API_KEY"] = self._api_key()
            wid = self._workspace()
            if wid:                                   # organisation keys that are not tied to one workspace
                env["ANTHROPIC_CUSTOM_HEADERS"] = f"anthropic-workspace-id: {wid}"
        if self.cfg.get("base_url"):
            env["ANTHROPIC_BASE_URL"] = self.cfg["base_url"]
        return env

    def command(self, prompt, resume, message=None):
        base = ["/opt/agents/claude/claude", "-p", "--model", self.cfg["model"], "--effort", self.cfg.get("effort", "low"),
                "--permission-mode", self.cfg.get("permission_mode", "auto"), "--strict-mcp-config",
                "--disallowedTools", "WebSearch", "WebFetch", "--output-format", "stream-json", "--verbose",
                *self.cfg.get("extra_args", [])]
        # "--" keeps the prompt from being read as a value of a multi-value flag such as --allowedTools
        if resume:
            return base + (["--resume", self.session] if self.session else ["--continue"]) + ["--", message or CONTINUE_STOP]
        return base + ["--", prompt]

    def _events(self, path):
        try:
            with open(path, errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            yield json.loads(line)
                        except ValueError:
                            continue
        except OSError:
            return

    def outcome(self, rc, stdout_path, stderr_path):
        res = None
        for e in self._events(stdout_path):
            if e.get("session_id"):
                self.session = e["session_id"]
            if e.get("type") == "result":
                res = e
        rtext = (str(res.get("result", "")) if res else "") + _tail(stderr_path, 4000)
        if not res:
            rtext += _tail(stdout_path, 4000)
        limited = bool(re.search(r"usage limit|limit reached|hit your .*limit", rtext, re.I)) and (res is None or res.get("is_error"))
        if limited:
            return {"status": "usage_limit", "reset": self.limit_reset(rtext)}
        if res is not None and not res.get("is_error") and rc == 0:
            return {"status": "ok"}
        if re.search(r"OAuth token has expired|authentication_error|Invalid API key|\b401\b", rtext, re.I):
            return {"status": "error", "detail": "authentication failed: " + rtext[-300:]}
        if re.search(r"overloaded|529|ECONNRESET|ETIMEDOUT|fetch failed|socket hang up|5\d\d", rtext, re.I):
            return {"status": "flake"}
        return {"status": "error", "detail": rtext[-600:]}

    def usage(self, stdout_paths):
        tot = {"input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 0,
               "turns": 0, "cost_usd": 0.0, "permission_denials": 0}
        for p in stdout_paths:
            for e in self._events(p):
                if e.get("type") == "result":
                    u = e.get("usage") or {}
                    for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"):
                        tot[k] += int(u.get(k) or 0)
                    tot["turns"] += int(e.get("num_turns") or 0)
                    tot["cost_usd"] += float(e.get("total_cost_usd") or 0)
                    tot["permission_denials"] += len(e.get("permission_denials") or [])
        tot["cost_usd"] = round(tot["cost_usd"], 4)
        return tot


class Fake(Agent):
    """A script instead of a model, for tests. cfg: script (file name in tests/probes), probes_dir,
    hosts (extra allow-list entries), limit_style (codex | claude)."""
    name = "fake"

    def __init__(self, cfg):
        super().__init__(cfg)
        self.limit_reset = claude_reset if cfg.get("limit_style") == "claude" else codex_reset
        self.own_sandbox = bool(cfg.get("own_sandbox"))     # the script starts a nested sandbox itself

    def version(self):
        return "fake"

    def mounts(self):
        return [Mount(str(Path(self.cfg["probes_dir"]).resolve()), "/opt/probes", ro=True)]

    def allow_hosts(self):
        return list(self.cfg.get("hosts", []))

    def command(self, prompt, resume, message=None):
        return ["bash", f"/opt/probes/{self.cfg['script']}", "resume" if resume else "start"]

    def outcome(self, rc, stdout_path, stderr_path):
        text = _tail(stdout_path) + _tail(stderr_path)
        if re.search(r"usage limit|limit reached", text, re.I) and rc != 0:
            return {"status": "usage_limit", "reset": self.limit_reset(text)}
        return {"status": "ok" if rc == 0 else "error"}


AGENTS = {"codex": Codex, "claude-code": ClaudeCode, "fake": Fake}


def get_agent(name, cfg):
    return AGENTS[name](cfg)
