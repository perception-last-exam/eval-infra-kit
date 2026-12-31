"""Agent adapters: how each agent CLI is mounted, authenticated, launched, resumed and read.

The container is the isolation boundary (Bryan, 2026-12-14, as in Harbor and inspect_swe): the CLIs' own
command sandboxes and approvals are off by default, run the way Harbor and Terminal-Bench 4.1 run them:
Codex danger-full-access, Antigravity --dangerously-skip-permissions, Claude Code bypassPermissions (with
IS_SANDBOX=1, which Claude Code needs to allow that as root). Keeping a sandbox on needs user namespaces and
mounts inside the container, which stock Docker, Kubernetes and Harbor do not allow. cfg own_sandbox=true
brings Codex's or Antigravity's back where the back end lets it nest; cfg permission_mode picks another Claude
Code mode (e.g. "auto"). Files that set an agent's rules (Codex's config.toml,
Antigravity's settings and hooks) are written by the runner before every attempt, so an edit the agent's
commands make never reaches the next attempt, and each such edit is counted in the row's auth_note.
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


def _to_local(dt, zone):
    """A wall-clock time in the named zone, as naive local time (what datetime.now() returns)."""
    try:
        from zoneinfo import ZoneInfo
        return dt.replace(tzinfo=ZoneInfo(zone)).astimezone().replace(tzinfo=None)
    except Exception:            # unknown zone name or no tz database: read it as local time
        return dt


def _bare_time_in(s, zone, now):
    """The next h[:mm]am/pm in the named zone (today or tomorrow there), as naive local time. Choosing the day in
    host time first and converting after can be a day off when the two zones are on different dates."""
    try:
        from zoneinfo import ZoneInfo
        z = ZoneInfo(zone)
    except Exception:
        return _bare_time(s, now)
    znow = now.astimezone(z).replace(tzinfo=None)          # a naive `now` is read as local time
    return _bare_time(s, znow).replace(tzinfo=z).astimezone().replace(tzinfo=None)


def claude_reset(text, now=None):
    now = now or datetime.now()
    m = re.search(r"limit reached\|(\d{10})", text)
    if m:
        return datetime.fromtimestamp(int(m.group(1)))
    # Weekly limits name the day: "resets Dec 15, 2am (America/Los_Angeles)". Without this the reset fell back
    # to 30 minutes, and every half-hour retry used one of the run's attempts (two runs ended so, 2026-12-12).
    m = re.search(r"resets (?:at |on )?([A-Z][a-z]{2}) (\d{1,2}),? (?:at )?(\d{1,2}(?::\d{2})?\s?[ap]m)(?: \(([^)]+)\))?", text, re.I)
    if m:
        try:
            t = m.group(3).lower().replace(" ", "")
            when = datetime.strptime(f"{m.group(1).title()} {int(m.group(2))} {now.year} {t}",
                                     "%b %d %Y %I:%M%p" if ":" in t else "%b %d %Y %I%p")
            if m.group(4):
                when = _to_local(when, m.group(4))
            if when < now - timedelta(days=1):           # "Jan 2" seen in late December
                when = when.replace(year=when.year + 1)
            return when
        except ValueError:
            pass
    m = re.search(r"resets (?:at )?(\d{1,2}(?::\d{2})?\s?[ap]m)(?: \(([^)]+)\))?", text, re.I)
    if m:
        try:
            return _bare_time_in(m.group(1), m.group(2), now) if m.group(2) else _bare_time(m.group(1), now)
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


def find_values(paths, values):
    """Which files contain one of the exact credential values that were handed to the agent. Never returns the values."""
    values = [v.encode() for v in values if isinstance(v, str) and len(v) >= 20]
    hits = []
    if not values:
        return hits
    for p in paths:
        try:
            if p.stat().st_size > 200 << 20:
                continue
            data = p.read_bytes()
        except OSError:
            continue
        n = sum(data.count(v) for v in values)
        if n:
            hits.append({"file": str(p), "count": n})
    return hits


def _token_values(obj, key=""):
    """String values stored under a key that names a credential (token, key, secret). Identifiers such as an
    account id are left out: the CLI writes those into its own session files, and they are not secrets."""
    if isinstance(obj, str):
        if re.search(r"token|key|secret|password", key, re.I) and len(obj) >= 20:
            yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _token_values(v, str(k))
    elif isinstance(obj, list):
        for v in obj:
            yield from _token_values(v, key)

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
        self.secrets = []         # exact credential values handed to the container; used only to look for leaks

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
    limit_reset = staticmethod(codex_reset)
    HOME = "/opt/state/codex"

    @property
    def own_sandbox(self):
        """Codex's bubblewrap sandbox: off unless cfg own_sandbox is true (then the back end must let it nest)."""
        return bool(self.cfg.get("own_sandbox", False))

    def _config_text(self):
        return (f'model = "{self.cfg["model"]}"\n'
                f'model_reasoning_effort = "{self.cfg.get("effort", "low")}"\n'
                'approval_policy = "never"\n'
                + ('sandbox_mode = "workspace-write"\n' if self.own_sandbox else 'sandbox_mode = "danger-full-access"\n')
                # Provider-side web search runs on OpenAI's servers through an allowed host, so the egress
                # proxy would never see it. Off unless a task explicitly asks for it.
                + f'web_search = "{self.cfg.get("web_search", "disabled")}"\n'
                'check_for_update_on_startup = false\n'   # no background call to github.com; versions are pinned by mount
                # metered runs: model calls go to the in-container relay and on to the host meter (top-level key)
                + ('model_provider = "r2s"\n' if self.metered else '')
                + ('\n[sandbox_workspace_write]\nnetwork_access = true\nwritable_roots = ["/home/agent"]\n' if self.own_sandbox else '')
                # plugins sync from github.com in the background; an eval run has no use for them
                + '\n[features]\nplugins = false\nremote_plugin = false\n'
                + (f'\n[model_providers.r2s]\nname = "r2s meter"\nbase_url = "{METER_URL}/v1"\nenv_key = "R2S_MODEL_KEY"\n'
                   'wire_api = "responses"\nsupports_websockets = false\n' if self.metered else ''))

    def _count_config_edit(self, path):
        """With its own sandbox off, the agent's commands can write CODEX_HOME. Count an edit of the runner's config."""
        try:
            if path.read_text() != self._config_text():
                self.config_edits = getattr(self, "config_edits", 0) + 1
        except FileNotFoundError:
            pass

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
        # Runner-owned, written before every attempt (resumes included): an edit the agent's commands made, such as
        # turning web search back on, never reaches the next attempt. Earlier it was written only once, and such an
        # edit survived a resume (Docker side's test, 2026-12-14).
        cfg_file = home / "config.toml"
        self._count_config_edit(cfg_file)
        cfg_file.write_text(self._config_text())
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
            try:
                self.secrets = list(_token_values(json.loads(dst.read_text())))
            except (OSError, ValueError):
                self.secrets = []
        elif self.metered:
            self.secrets = [self._api_key()]          # fail early if the host has no key; the key must never show up inside
            env["R2S_MODEL_KEY"] = METER_PLACEHOLDER  # the meter swaps in the real key outside the container
        else:
            env["CODEX_API_KEY"] = self._api_key()
            self.secrets = [env["CODEX_API_KEY"]]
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
        self._count_config_edit(Path(state_dir) / "codex" / "config.toml")      # an edit in the last attempt
        if getattr(self, "config_edits", 0):
            note["config_edited_by_agent"] = self.config_edits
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
            tok = ""
            for name in (self.cfg.get("token_env"), "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_OAUTH_TOKEN", "CLAUDE_OAuth_token"):
                if name and os.environ.get(name):
                    tok = os.environ[name].strip()
                    break
            f = Path(self.cfg.get("token_file") or Path.home() / ".config" / "r2s" / "claude_oauth_token")
            if not tok and f.exists():
                tok = f.read_text().strip()
            if not tok:
                raise RuntimeError("no Claude Code subscription token; run `claude setup-token` and put the token in "
                                   f"{f} (mode 600) or CLAUDE_CODE_OAUTH_TOKEN, or use --auth api-key")
            env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
            self.secrets = [tok]
        elif self.metered:
            self.secrets = [self._api_key()]          # fail early if the host has no key; the key must never show up inside
            env["ANTHROPIC_API_KEY"] = METER_PLACEHOLDER
            env["ANTHROPIC_BASE_URL"] = METER_URL     # the meter adds the real key and the workspace header
        else:
            env["ANTHROPIC_API_KEY"] = self._api_key()
            self.secrets = [env["ANTHROPIC_API_KEY"]]
            wid = self._workspace()
            if wid:                                   # organisation keys that are not tied to one workspace
                env["ANTHROPIC_CUSTOM_HEADERS"] = f"anthropic-workspace-id: {wid}"
        if self.cfg.get("base_url"):
            env["ANTHROPIC_BASE_URL"] = self.cfg["base_url"]
        env["IS_SANDBOX"] = "1"       # Claude Code refuses bypassPermissions as root without it (Harbor sets it too)
        return env

    def command(self, prompt, resume, message=None):
        base = ["/opt/agents/claude/claude", "-p", "--model", self.cfg["model"], "--effort", self.cfg.get("effort", "low"),
                # bypassPermissions as in Harbor and Terminal-Bench 4.1 (Bryan, 2026-12-14); the container isolates.
                # Deny rules still apply in that mode, so the web tools stay off.
                "--permission-mode", self.cfg.get("permission_mode", "bypassPermissions"), "--strict-mcp-config",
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
        # `usage` in a result line covers the main conversation of that attempt only. `modelUsage` and `total_cost_usd` cover
        # everything, subagents included, and run on across the attempts of one session: take the last of each session.
        last, open_attempt = {}, False
        for p in stdout_paths:
            for e in self._events(p):
                if e.get("type") == "assistant":
                    open_attempt = True
                elif e.get("type") == "result":
                    open_attempt = False
                    last[e.get("session_id")] = e
                    tot["turns"] += int(e.get("num_turns") or 0)
                    tot["permission_denials"] += len(e.get("permission_denials") or [])
        names = {"input_tokens": "inputTokens", "cache_read_input_tokens": "cacheReadInputTokens",
                 "cache_creation_input_tokens": "cacheCreationInputTokens", "output_tokens": "outputTokens"}
        for e in last.values():
            for m in (e.get("modelUsage") or {}).values():
                for k, name in names.items():
                    tot[k] += int(m.get(name) or 0)
            tot["cost_usd"] += float(e.get("total_cost_usd") or 0)
        tot["cost_usd"] = round(tot["cost_usd"], 4)
        if open_attempt or not last:      # stopped before its last result line (a time limit): the counts above miss that part
            tot["usage_incomplete"] = True
        return tot


class Antigravity(Agent):
    """Google Antigravity's command-line agent (`agy`), on the signed-in subscription.

    Login: a per-trial copy of the host's `antigravity-oauth-token`, removed afterwards. The CLI keeps its state
    under $HOME/.gemini, so the copy lives in the trial's home folder.
    Permissions (Bryan, 2026-12-14): the CLI's terminal sandbox is off by default and the container isolates, as in
    Harbor (`--dangerously-skip-permissions`). Headless agy without its sandbox would refuse every command that needs
    a person's approval, so its approvals are skipped too. The agent's commands can then read its login file and
    write ~/.gemini (as with Codex); the runner rewrites settings.json and the hooks before every attempt and counts
    edits. cfg own_sandbox=true brings back the earlier setup: the terminal sandbox (kernel namespaces, so the back
    end must let it nest), which hides ~/.gemini from commands, and the in-container gateway below.
    Network, with its sandbox on: commands inside it reach the outside only through the CLI's own proxy, which connects
    out directly and ignores HTTPS_PROXY. The in-container gateway (incontainer/gateway.py) catches those
    connections and passes them to the host's allow-list proxy, so the same allow-list covers them. Its own
    proxy also keeps a domain list (`read_url` rules, cfg sandbox_urls). The CLI's model traffic uses HTTPS_PROXY.
    Web tools: `search_web` (and the URL reader) can run on Google's side through the allowed model host, where the
    allow-list cannot see them, so the CLI's own web, URL and browser tools are refused with PreToolUse hooks in the
    user-level hooks.json (~/.gemini/config, hidden from the agent's commands like the rest of ~/.gemini); in headless
    runs a hook's "deny" is final. As for Codex (web_search off) and Claude Code (WebSearch/WebFetch disallowed).
    cfg: model (an id from `agy models`; the effort is part of it), mode (only for accounts that offer `auto`),
    binary, token_file, hosts, sandbox_urls, sandbox_read, sandbox_write, allow, deny, settings,
    deny_tools (tool-name regexes refused by the hooks; [] turns the hooks off)."""
    name = "antigravity"

    @property
    def own_sandbox(self):
        """The CLI's terminal sandbox: off unless cfg own_sandbox is true (then the back end must let it nest)."""
        return bool(self.cfg.get("own_sandbox", False))

    def _count_rule_edits(self, state_dir):
        """Count an edit of the runner's hooks file, which refuses the web tools (possible with the CLI's sandbox off).
        settings.json is rewritten too but not checked: the CLI may write it itself."""
        for f in [self._home(state_dir).parent / "config" / "hooks.json"]:
            want = getattr(self, "_written", {}).get(str(f))
            try:
                if want is not None and f.read_text() != want:
                    self.config_edits = getattr(self, "config_edits", 0) + 1
            except FileNotFoundError:
                if want is not None:
                    self.config_edits = getattr(self, "config_edits", 0) + 1
    STATE = ".gemini/antigravity-cli"
    TOKEN = "antigravity-oauth-token"
    # Tool-name regexes the PreToolUse hooks refuse (names from the CLI's tool list, e.g. agy 1.5.28-1.5.30).
    DENY_TOOLS = ["search_web", "read_url_content", "search_marketplace", ".*browser.*"]
    DENY_REASON = "Web search, URL reading and browser tools are turned off in this sandbox."
    HOSTS = ["cloudcode-pa.googleapis.com", "daily-cloudcode-pa.googleapis.com", "oauth2.googleapis.com",
             "www.googleapis.com", "aicode.googleapis.com", "antigravity.google"]

    def _exe(self):
        return Path(self.cfg.get("binary") or shutil.which("agy") or "").resolve()

    def version(self):
        try:
            import subprocess
            return subprocess.run([str(self._exe()), "--version"], capture_output=True, text=True, timeout=20).stdout.strip() or "unknown"
        except (OSError, Exception):
            return "unknown"

    def mounts(self):
        return [Mount(str(self._exe()), "/opt/agents/agy/agy", ro=True)]

    def allow_hosts(self):
        return list(self.cfg.get("hosts") or self.HOSTS)

    def _home(self, state_dir):
        return Path(state_dir).parent / "home" / self.STATE

    def prepare(self, state_dir):
        home = self._home(state_dir)
        home.mkdir(parents=True, exist_ok=True)
        self._count_rule_edits(state_dir)          # before writing them again for this attempt
        urls = self.cfg.get("sandbox_urls")
        if urls is None:
            # same hosts as the "installs" profile in trial.py (no model downloads, 2026-12-12); keep the two in step
            urls = ["pypi.org", "files.pythonhosted.org", "github.com", "codeload.github.com", "raw.githubusercontent.com",
                    "download.blender.org"]
        # What the CLI's sandbox shows to commands beyond the workspace. Blender and the GPU libraries that
        # Apptainer adds live outside the folders it mounts by default.
        ro = self.cfg.get("sandbox_read", ["/task", "/opt/blender", "/.singularity.d"])
        rw = self.cfg.get("sandbox_write", ["/work", "/tmp", "/home/agent/.nv", "/home/agent/.local",
                                            "/home/agent/.cache", "/home/agent/.config/blender"])
        for p in rw:                                   # a folder must exist before the sandbox can mount it
            if p.startswith("/home/agent/"):
                (Path(state_dir).parent / "home" / p[len("/home/agent/"):]).mkdir(parents=True, exist_ok=True)
        settings = {
            "enableTerminalSandbox": self.own_sandbox,
            "trustedWorkspaces": ["/work"],
            "permissions": {
                "allow": [f"read_url({u})" for u in urls] + [f"read_file({p})" for p in ro] + [f"write_file({p})" for p in rw]
                         + list(self.cfg.get("allow", [])),
                "deny": ["execute_url(*)", "mcp(*)", *self.cfg.get("deny", [])],
            },
        }
        if self.cfg.get("mode"):
            settings["agentMode"] = self.cfg["mode"]
        settings.update(self.cfg.get("settings", {}))
        (home / "settings.json").write_text(json.dumps(settings, indent=1))
        self._written = {}
        hooks = home.parent / "config" / "hooks.json"          # ~/.gemini/config/hooks.json, the user-level file
        deny_tools = self.cfg.get("deny_tools", self.DENY_TOOLS)
        if deny_tools:
            hooks.parent.mkdir(parents=True, exist_ok=True)
            out = json.dumps({"decision": "deny", "reason": self.DENY_REASON})
            cmd = "cat >/dev/null; printf '%s' '" + out.replace("'", "") + "'"   # read the payload, then refuse
            group = lambda m: {"matcher": m, "hooks": [{"type": "command", "command": cmd, "timeout": 10}]}   # noqa: E731
            hooks.write_text(json.dumps({"r2s-no-web-tools": {"PreToolUse": [group(m) for m in deny_tools]}}, indent=1))
            self._written[str(hooks)] = hooks.read_text()
        src = Path(self.cfg.get("token_file") or Path.home() / self.STATE / self.TOKEN)
        if not src.exists():
            raise RuntimeError("no Antigravity login found; run `agy` on the host once and sign in")
        dst = home / self.TOKEN
        shutil.copyfile(src, dst)
        os.chmod(dst, 0o600)
        self._auth = {"src": str(src), "sha": sha256_file(src)}
        try:
            self.secrets = list(_token_values(json.loads(dst.read_text())))
        except (OSError, ValueError):
            self.secrets = []
        env = {"PATH_PREPEND": "/opt/agents/agy"}
        if self.own_sandbox and self.cfg.get("gateway", True):
            env["R2S_GATEWAY"] = "1"          # see incontainer/entry.sh: lets its sandbox proxy reach the allow-list
        # Without its sandbox the CLI's commands use HTTPS_PROXY like every other agent's: no gateway needed.
        return env

    def cleanup(self, state_dir):
        note = {}
        dst = self._home(state_dir) / self.TOKEN
        a = getattr(self, "_auth", None)
        if dst.exists() and a and sha256_file(dst) != a["sha"]:
            # The CLI renewed its access token inside the container. The host keeps its own copy: the long-lived
            # part does not change, and the host CLI renews for itself.
            note["login_refreshed"] = "inside the container only; host copy untouched"
        self._count_rule_edits(state_dir)            # an edit in the last attempt
        if getattr(self, "config_edits", 0):
            note["config_edited_by_agent"] = self.config_edits
        try:
            dst.unlink()
        except FileNotFoundError:
            pass
        return note

    def command(self, prompt, resume, message=None):
        base = ["/opt/agents/agy/agy", "--model", self.cfg["model"], "--sandbox" if self.own_sandbox else "--dangerously-skip-permissions",
                "--output-format", "stream-json", "--print-timeout", "0s", *self.cfg.get("extra_args", [])]
        if self.cfg.get("mode"):
            base += ["--mode", self.cfg["mode"]]
        if resume and self.session:
            return base + ["--conversation", self.session, "--print=" + (message or CONTINUE_STOP)]
        if resume:
            return base + ["--continue", "--print=" + (message or CONTINUE_STOP)]
        return base + ["--print=" + prompt]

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

    def _host_reset(self):
        """When the tightest exhausted Gemini bucket refills, read from `agy usage` on the host."""
        try:
            import subprocess
            r = subprocess.run([str(self._exe()), "usage", "--json"], capture_output=True, text=True, timeout=60)
            groups = json.loads(r.stdout)["command"]["data"]["groups"]
            fam = "claude" if "claude" in self.cfg.get("model", "") else "gemini"
            resets = []
            for g in groups:
                if fam not in g.get("name", "").lower():
                    continue
                for b in g.get("buckets", []):
                    if float(b.get("remaining_fraction", 1)) <= 0.02:
                        resets.append(datetime.strptime(b["reset_time"], "%Y-%m-%dT%H:%M:%SZ"))
            if resets:
                utc = max(resets)
                return utc + (datetime.now() - datetime.utcnow())
        except Exception:
            pass
        return None

    def outcome(self, rc, stdout_path, stderr_path):
        res, denied = None, 0
        for e in self._events(stdout_path):
            if e.get("event") == "init" and e.get("conversation_id"):
                self.session = e["conversation_id"]
            if e.get("event") == "result":
                res = e.get("result") or {}
                if res.get("conversation_id"):
                    self.session = res["conversation_id"]
                denied = len(res.get("denied_actions") or [])
        err = _tail(stderr_path, 6000)
        text = (json.dumps(res)[-4000:] if res else _tail(stdout_path, 4000)) + err
        failed = res is None or res.get("status") != "SUCCESS" or rc != 0
        if failed:
            # The wording of a quota stop is not documented, so the account's own quota readout decides first:
            # an empty bucket on a failed attempt is a usage limit whatever the message says.
            reset = self._host_reset()
            if reset or re.search(r"quota|usage limit|rate.?limit|resource.?exhausted|\b429\b|limit (?:reached|exceeded)", text, re.I):
                return {"status": "usage_limit", "reset": reset or datetime.now() + timedelta(minutes=30)}
        if re.search(r"authentication (required|failed)|please visit the url to log in|\b401\b|unauthenticated", text, re.I) and failed:
            return {"status": "error", "detail": "authentication failed: " + err[-300:]}
        if not failed:
            o = {"status": "ok"}
            if denied:
                o["detail"] = f"{denied} kinds of action were refused because nobody could approve them"
            return o
        if re.search(r"unavailable|overloaded|deadline exceeded|connection (reset|refused|closed)|timed? ?out|EOF|\b5\d\d\b|stream (error|closed)", text, re.I):
            return {"status": "flake", "detail": text[-300:]}
        return {"status": "error", "detail": text[-600:]}

    def usage(self, stdout_paths):
        tot = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "turns": 0,
               "commands": 0, "denied_actions": 0}
        for p in stdout_paths:
            for e in self._events(p):
                if e.get("event") == "result":
                    r = e.get("result") or {}
                    u = r.get("usage") or {}
                    for k in ("input_tokens", "cache_read_tokens", "output_tokens", "thinking_tokens"):
                        tot[k] += int(u.get(k) or 0)
                    tot["turns"] += int(r.get("num_turns") or 0)
                    tot["denied_actions"] += len(r.get("denied_actions") or [])
                elif e.get("event") == "step_update":
                    s = e.get("step_update") or {}
                    if s.get("tool_name") == "run_command" and s.get("state") == "DONE":
                        tot["commands"] += 1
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
        if re.search(r"usage limit|limit reached|hit your .*limit", text, re.I) and rc != 0:     # same forms as ClaudeCode
            return {"status": "usage_limit", "reset": self.limit_reset(text)}
        return {"status": "ok" if rc == 0 else "error"}


AGENTS = {"codex": Codex, "claude-code": ClaudeCode, "antigravity": Antigravity, "fake": Fake}


def get_agent(name, cfg):
    return AGENTS[name](cfg)
