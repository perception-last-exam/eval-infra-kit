"""Harbor's built-in agents with three things our runs need and Harbor 0.27.0 does not do:

1. Subscription usage limits are waited out and the SAME session is resumed (Harbor ends the trial with
   ApiUsageLimitError, and a retry starts from scratch). The reset time is read with the r2s sandbox's own parsers.
   Waits are recorded in /logs/agent/limit-waits.jsonl. The agent timeout still counts wall-clock time, so give a
   long --agent-timeout and keep the task's working-time budget in mind.
2. Antigravity with a Google sign-in (the OAuth token file `agy` writes on the host). Harbor's adapter accepts only a
   Gemini API key, an enterprise gateway or ADC, and refuses sign-in on purpose.
3. Antigravity's web tools refused by a PreToolUse hook, as in r2s (agy's search_web runs on Google's side, through
   the allowed model host, so a network allow-list cannot stop it; Harbor turns web tools off only for agents that
   declare native web tools, and its Antigravity adapter does not).
4. Tokens and cost (harbor/README.md, "Tokens and cost"). Harbor fills them from the agent's own logs, as for the
   Terminal-Bench leaderboard. Two gaps are closed here: Antigravity runs are priced (Harbor looks up agy's model
   name, e.g. gemini-4-carbon-high, which LiteLLM's price table does not list, and leaves the cost empty), and
   Antigravity's usage before a usage-limit resume is counted. Prices come from harbor/prices.json, a pinned copy
   of LiteLLM's entries for our models, loaded into LiteLLM when this module is imported. Every trial records the
   price table and its number of limit waits under agent_result.metadata.r2s_usage.

  -a r2s_harbor.agents:LimitWaitCodex | LimitWaitClaudeCode | AntigravityLogin
"""
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from harbor.agents.installed.antigravity_cli import AntigravityCli
from harbor.agents.installed.claude_code import ClaudeCode
from harbor.agents.installed.codex import Codex

KIT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(KIT / "sandbox"))
from r2s.agents import CONTINUE_STOP, claude_reset, codex_reset  # noqa: E402

from .prices import EFFORT_SUFFIX, litellm_price, litellm_version, price_keys  # noqa: E402,F401

MAX_WAITS = int(os.environ.get("R2S_HARBOR_MAX_LIMIT_WAITS", "48"))
MAX_WAIT_S = 8 * 86400

def kept_logs(logs_dir, name):
    """Earlier attempts' copies of a log (<name>.0, <name>.1, ...), oldest first."""
    found = [p for p in Path(logs_dir).glob(name + ".*") if p.suffix[1:].isdigit()]
    return sorted(found, key=lambda p: int(p.suffix[1:]))


class _LimitWait:
    LIMIT_RE = re.compile(r"usage limit|limit reached|hit your .*limit", re.I)
    LOG_NAMES: tuple = ()
    reset_parser = staticmethod(codex_reset)

    async def _tail_logs(self, environment, nbytes=20000):
        names = " ".join(f"{self.environment_logs_dir.as_posix()}/{n}" for n in self.LOG_NAMES)
        r = await environment.exec(f"for f in {names}; do [ -f \"$f\" ] && tail -c {nbytes} \"$f\"; done; true", user="root")
        return (r.stdout or "") + (r.stderr or "")

    async def _keep_logs(self, environment, n):
        """tee overwrites the agent's log on the next run; keep each earlier one as <name>.<n>."""
        d = self.environment_logs_dir.as_posix()
        cmd = "; ".join(f'[ -f "{d}/{x}" ] && cp "{d}/{x}" "{d}/{x}.{n}"' for x in self.LOG_NAMES)
        await environment.exec(cmd + "; true", user="root")

    def _record(self, row):
        try:
            p = Path(self.logs_dir) / "limit-waits.jsonl"
            with open(p, "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass

    async def _host_reset(self, text):
        return None

    async def run(self, instruction, environment, context):
        waits, attempt = 0, 0
        # Working-time budget, as r2s counts it (limit waits excluded). Harbor's own agent timeout counts wall-clock
        # time, waits included, so with this set give Harbor a longer --agent-timeout.
        budget = float(os.environ.get("R2S_HARBOR_ACTIVE_S") or 0) or None
        used = 0.0
        while True:
            err = None
            t0 = time.time()
            try:
                coro = super().run(instruction if attempt == 0 else CONTINUE_STOP, environment, context)
                if budget is not None:
                    await asyncio.wait_for(coro, max(1.0, budget - used))
                else:
                    await coro
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                self._record({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "working_time_budget_s": budget, "used_s": round(used + time.time() - t0)})
                raise
            except Exception as e:                      # noqa: BLE001  inspected below, re-raised unless it is a limit
                err = e
            finally:
                used += time.time() - t0
                self._record({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "attempt": attempt, "worked_s": round(time.time() - t0),
                              "used_s": round(used)})
            text = (await self._tail_logs(environment)) + (str(err) if err else "")
            limited = bool(self.LIMIT_RE.search(text[-8000:]))
            if not limited:
                if err:
                    raise err
                return
            if waits >= MAX_WAITS:
                raise err or RuntimeError("usage limit: too many waits")
            reset = (await self._host_reset(text)) or self.reset_parser(text[-8000:])
            wait = min(max((reset - datetime.now()).total_seconds() + 120, 60), MAX_WAIT_S)
            self._record({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "attempt": attempt, "reset": reset.isoformat(),
                          "wait_s": round(wait), "error": type(err).__name__ if err else None,
                          "message": (self.LIMIT_RE.search(text[-8000:]).group(0))})
            self.logger.warning(f"usage limit; waiting {wait / 3600:.2f} h until {reset}, then resuming the session")
            await self._keep_logs(environment, attempt)
            await asyncio.sleep(wait)
            waits += 1
            attempt += 1
            self._resume = True
            self._limit_waits = waits

    def populate_context_post_run(self, context):
        super().populate_context_post_run(context)
        note = {"price_table": litellm_version(), "limit_waits": getattr(self, "_limit_waits", 0)}
        if note["limit_waits"] and isinstance(self, ClaudeCode):
            # Tokens come from the session file, which a resumed session extends. The cost comes from the last
            # `result` line, which Claude Code writes per process; whether it includes earlier processes is untested.
            note["cost"] = "may leave out the attempts before a resume"
        if getattr(self, "_price_key", None):
            note["price_key"] = self._price_key
        context.metadata = {**(context.metadata or {}), "r2s_usage": note}


class LimitWaitCodex(_LimitWait, Codex):
    LOG_NAMES = ("codex.txt",)
    LIMIT_RE = re.compile(r"usage limit", re.I)
    reset_parser = staticmethod(codex_reset)

    @staticmethod
    def name() -> str:
        return "codex"


class LimitWaitClaudeCode(_LimitWait, ClaudeCode):
    LOG_NAMES = ("claude-code.txt",)
    reset_parser = staticmethod(claude_reset)

    @staticmethod
    def name() -> str:
        return "claude-code"


class _AgyUsage:
    """Antigravity's tokens and cost as Harbor reads them (the stream-json usage blocks; cache reads added to input,
    thinking already inside output), with the model priced and every attempt counted."""

    def _compute_cost_from_pricing(self, prompt_tokens, completion_tokens, cached_tokens):
        """Harbor's formula, with agy's model name mapped to LiteLLM's key (gemini-4-carbon-high -> gemini/gemini-4-carbon)."""
        key, p = litellm_price(self.model_name)
        self._price_key = key
        if p is None:
            return None
        input_rate = p.get("input_cost_per_token") or 0.0
        output_rate = p.get("output_cost_per_token") or 0.0
        cache_read_rate = p.get("cache_read_input_token_cost") or input_rate
        uncached = max(0, (prompt_tokens or 0) - (cached_tokens or 0))
        return uncached * input_rate + (cached_tokens or 0) * cache_read_rate + (completion_tokens or 0) * output_rate

    def _stream_usage_totals(self):
        """After a usage-limit resume, count every attempt. Each resumed process writes a new stream log (the earlier
        ones are kept as <log>.<n>). Its closing `result` total may or may not include the earlier processes, so
        across attempts the per-step usage blocks are summed instead, each step once (keyed by conversation and step,
        the largest value kept, as Harbor does within one log). In a single log the steps add up to the result total
        (checked on a 101-step Gemini 4 Carbon run, 2026-12-17)."""
        name = self._STREAM_LOG_FILENAME
        earlier = kept_logs(self.logs_dir, name)
        if not earlier:
            return super()._stream_usage_totals()
        current = Path(self.logs_dir) / name
        files = earlier + ([current] if current.is_file() else [])
        return agy_step_usage(files)


def agy_step_usage(files):
    """(prompt incl. cache reads, completion, cache reads) summed over agy's step_update usage blocks in these stream
    logs. Within one log a step is counted once with its largest values (a repeat restates it, as Harbor reads it).
    Across logs a step seen before with the same usage is a replay and is skipped; with other usage it is a new step
    (a resumed process might number its steps from 1 again), so it is counted."""
    num = lambda v: int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
    seen, vals = set(), []
    for f in files:
        steps, unkeyed = {}, []
        for line in Path(f).read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("event") != "step_update":
                continue
            st = e.get("step_update") or {}
            u = st.get("usage")
            if not isinstance(u, dict):
                continue
            cached = num(u.get("cache_read_tokens"))
            t = (num(u.get("input_tokens")) + cached, num(u.get("output_tokens")), cached)
            idx = st.get("step_index")
            if isinstance(idx, bool) or not isinstance(idx, int):
                unkeyed.append(t)
                continue
            key = (st.get("conversation_id"), idx)
            steps[key] = tuple(max(x, y) for x, y in zip(steps.get(key, (0, 0, 0)), t))
        for key, t in steps.items():
            if (key, t) not in seen:
                seen.add((key, t))
                vals.append(t)
        vals += [t for t in unkeyed if ("unkeyed", t) not in seen]
        seen.update(("unkeyed", t) for t in unkeyed)
    return tuple(sum(v[i] for v in vals) for i in range(3)) if vals else None


class AntigravityLogin(_LimitWait, _AgyUsage, AntigravityCli):
    """agy with the host's Google sign-in. The token file goes into the container for the run and is removed after
    it; agy's web tools are refused by a hook (same text and tool list as r2s's adapter)."""
    LOG_NAMES = ()
    LIMIT_RE = re.compile(r"quota|usage limit|resource.?exhausted|\b429\b|limit (?:reached|exceeded)", re.I)
    reset_parser = staticmethod(codex_reset)
    TOKEN_SRC = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    SENTINEL = "r2s-harbor-google-login"
    DENY_TOOLS = ["search_web", "read_url_content", "search_marketplace", ".*browser.*"]
    DENY_REASON = "Web search, URL reading and browser tools are turned off in this sandbox."

    @staticmethod
    def name() -> str:
        return "antigravity-cli"

    def _resolve_api_key(self):
        return self.SENTINEL                     # stands in for a key; removed from every command's environment

    async def exec_as_agent(self, environment, command, env=None, cwd=None, timeout_sec=None):
        if env and env.get("GEMINI_API_KEY") == self.SENTINEL:
            env = {k: v for k, v in env.items() if k != "GEMINI_API_KEY"}
        return await super().exec_as_agent(environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec)

    def _build_settings_config(self, model=None, register_model=True):
        config = super()._build_settings_config(model, register_model)
        config.pop("modelProvider", None)        # no API-key provider: agy then uses the signed-in Google account
        return config

    def build_cli_flags(self):
        flags = super().build_cli_flags() or ""
        return (flags + " --continue").strip() if getattr(self, "_resume", False) else flags

    def _stream_names(self):
        return tuple(n for n in (getattr(self, "_STREAM_LOG_FILENAME", None), getattr(self, "_STDERR_LOG_FILENAME", None)) if n)

    async def _tail_logs(self, environment, nbytes=20000):
        self.LOG_NAMES = self._stream_names()
        return await super()._tail_logs(environment, nbytes)

    async def _host_reset(self, text):
        """The account's own quota readout (`agy usage --json` on the host), as r2s does."""
        try:
            proc = await asyncio.create_subprocess_exec(str(Path.home() / ".local/bin/agy"), "usage", "--json",
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), 60)
            groups = json.loads(out)["command"]["data"]["groups"]
            resets = [datetime.strptime(b["reset_time"], "%Y-%m-%dT%H:%M:%SZ") for g in groups if "gemini" in g.get("name", "").lower()
                      for b in g.get("buckets", []) if float(b.get("remaining_fraction", 1)) <= 0.02]
            if resets:
                return max(resets) + (datetime.now() - datetime.utcnow())
        except Exception:                               # noqa: BLE001
            pass
        return None

    async def run(self, instruction, environment, context):
        if not self.TOKEN_SRC.is_file():
            raise RuntimeError("no Antigravity sign-in on this host: run `agy` once and sign in")
        home = (await environment.exec("printf %s \"$HOME\"")).stdout.strip() or "/root"
        state = f"{home}/.gemini/antigravity-cli"
        await environment.exec(f"mkdir -p {state} {home}/.gemini/config && chmod 700 {home}/.gemini", user="root")
        await environment.upload_file(self.TOKEN_SRC, f"{state}/antigravity-oauth-token")
        await environment.exec(f"chmod 600 {state}/antigravity-oauth-token", user="root")
        local = await _install_no_web_hooks(self, environment, home)
        try:
            await super().run(instruction, environment, context)
        finally:
            await environment.exec(f"rm -f {state}/antigravity-oauth-token", user="root")
            if await _hooks_edited(environment, home, local):
                self._record({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "hooks_edited_by_agent": True})


async def _install_no_web_hooks(agent, environment, home):
    """Write agy's user-level hooks.json that refuses its web tools (search_web runs on Google's side, where an
    allow-list cannot see it). Returns the local copy, to compare with what is there after the run."""
    out = json.dumps({"decision": "deny", "reason": AntigravityLogin.DENY_REASON})
    cmd = "cat >/dev/null; printf '%s' '" + out.replace("'", "") + "'"
    hooks = {"r2s-no-web-tools": {"PreToolUse": [{"matcher": m, "hooks": [{"type": "command", "command": cmd, "timeout": 10}]}
                                                 for m in AntigravityLogin.DENY_TOOLS]}}
    local = Path(agent.logs_dir) / "hooks.json"
    local.write_text(json.dumps(hooks, indent=1))
    await environment.exec(f"mkdir -p {home}/.gemini/config", user="root")
    await environment.upload_file(local, f"{home}/.gemini/config/hooks.json")
    return local


async def _hooks_edited(environment, home, local):
    r = await environment.exec(f"cat {home}/.gemini/config/hooks.json 2>/dev/null", user="root")
    return (r.stdout or "") != local.read_text()


class AntigravityNoWeb(_AgyUsage, AntigravityCli):
    """Harbor's own Antigravity agent (API key, as Harbor runs it) with agy's web tools refused by the same hook as
    AntigravityLogin. Stock `-a antigravity-cli` leaves search_web on. Use: -a r2s_harbor.agents:AntigravityNoWeb"""

    def populate_context_post_run(self, context):
        super().populate_context_post_run(context)
        note = {"price_table": litellm_version(), "limit_waits": 0, "price_key": getattr(self, "_price_key", None)}
        context.metadata = {**(context.metadata or {}), "r2s_usage": note}

    @staticmethod
    def name() -> str:
        return "antigravity-cli"

    async def run(self, instruction, environment, context):
        home = (await environment.exec("printf %s \"$HOME\"")).stdout.strip() or "/root"
        local = await _install_no_web_hooks(self, environment, home)
        try:
            await super().run(instruction, environment, context)
        finally:
            if await _hooks_edited(environment, home, local):
                (Path(self.logs_dir) / "hooks-edited-by-agent.txt").write_text("the agent changed hooks.json during the run\n")
