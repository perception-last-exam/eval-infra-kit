#!/usr/bin/env python3
"""Unit tests for the parts that handle logins, limits and the allow-list. Uses dummy files only:
no real credential is read, no container is started, no model is called.

Run: python tests/test_units.py
"""
import json
import re
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from r2s.agents import ClaudeCode, Codex, claude_reset, codex_reset, count_secrets  # noqa: E402
from r2s.egress import host_allowed, is_ip_literal  # noqa: E402

results = []


def case(name):
    def deco(fn):
        try:
            fn()
            results.append((name, True, ""))
        except Exception as e:                      # an assertion or any crash is a failure
            results.append((name, False, f"{type(e).__name__}: {e}"))
        return fn
    return deco


def fake_login(d, age_days=0.0, text='{"tokens": "DUMMY-LOGIN-A"}'):
    p = Path(d) / "host" / "auth.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    old = time.time() - age_days * 86400
    os.utime(p, (old, old))
    return p


# ---------------- Codex subscription login ----------------

@case("Codex: a login older than 7.5 days is refused before anything is copied")
def _():
    with tempfile.TemporaryDirectory() as d:
        login = fake_login(d, age_days=9)
        a = Codex({"model": "m", "auth": "subscription", "auth_file": str(login)})
        try:
            a.prepare(Path(d) / "state")
            raise AssertionError("old login was accepted")
        except RuntimeError as e:
            assert "days old" in str(e)
        assert not (Path(d) / "state" / "codex" / "auth.json").exists()


@case("Codex: login is copied in with mode 600 and removed afterwards; host file untouched")
def _():
    with tempfile.TemporaryDirectory() as d:
        login = fake_login(d, age_days=1)
        before = login.read_text()
        a = Codex({"model": "m", "auth": "subscription", "auth_file": str(login)})
        env = a.prepare(Path(d) / "state")
        copy = Path(d) / "state" / "codex" / "auth.json"
        assert copy.read_text() == before and oct(copy.stat().st_mode)[-3:] == "600"
        assert "CODEX_API_KEY" not in env and env["CODEX_HOME"] == "/opt/state/codex"
        note = a.cleanup(Path(d) / "state")
        assert not copy.exists() and login.read_text() == before and note == {}
        assert not Path(str(login) + ".r2s-bak").exists()


@case("Codex: a login refreshed inside the container is handed back to the host, with a backup")
def _():
    with tempfile.TemporaryDirectory() as d:
        login = fake_login(d, age_days=1)
        a = Codex({"model": "m", "auth": "subscription", "auth_file": str(login)})
        a.prepare(Path(d) / "state")
        copy = Path(d) / "state" / "codex" / "auth.json"
        copy.write_text('{"tokens": "DUMMY-LOGIN-B-refreshed"}')          # what the CLI does on refresh
        note = a.cleanup(Path(d) / "state")
        assert "copied back" in note.get("login_refreshed", "")
        assert "DUMMY-LOGIN-B" in login.read_text() and oct(login.stat().st_mode)[-3:] == "600"
        assert "DUMMY-LOGIN-A" in Path(str(login) + ".r2s-bak").read_text()
        assert not copy.exists()


@case("Codex: if the host login also changed, the host copy is kept and the conflict is reported")
def _():
    with tempfile.TemporaryDirectory() as d:
        login = fake_login(d, age_days=1)
        a = Codex({"model": "m", "auth": "subscription", "auth_file": str(login)})
        a.prepare(Path(d) / "state")
        (Path(d) / "state" / "codex" / "auth.json").write_text('{"tokens": "DUMMY-LOGIN-B"}')
        login.write_text('{"tokens": "DUMMY-LOGIN-C-host"}')
        note = a.cleanup(Path(d) / "state")
        assert "CONFLICT" in note.get("login_refreshed", "") and "DUMMY-LOGIN-C" in login.read_text()
        assert not (Path(d) / "state" / "codex" / "auth.json").exists()


@case("Codex: no login file gives a clear error")
def _():
    with tempfile.TemporaryDirectory() as d:
        a = Codex({"model": "m", "auth": "subscription", "auth_file": str(Path(d) / "missing.json")})
        try:
            a.prepare(Path(d) / "state")
            raise AssertionError("missing login was accepted")
        except RuntimeError as e:
            assert "codex login" in str(e)


@case("Codex: own sandbox off by default (the container isolates), on with own_sandbox; web search stays off either way")
def _():
    with tempfile.TemporaryDirectory() as d:
        login = fake_login(d, age_days=1)
        a = Codex({"model": "gpt-x", "effort": "low", "auth": "subscription", "auth_file": str(login)})
        a.prepare(Path(d) / "state")
        cfg = (Path(d) / "state" / "codex" / "config.toml").read_text()
        assert not a.own_sandbox and 'sandbox_mode = "danger-full-access"' in cfg and "[sandbox_workspace_write]" not in cfg
        assert 'approval_policy = "never"' in cfg and 'web_search = "disabled"' in cfg
        b = Codex({"model": "gpt-x", "effort": "low", "auth": "subscription", "auth_file": str(login), "own_sandbox": True})
        b.prepare(Path(d) / "state-b")
        cfg_b = (Path(d) / "state-b" / "codex" / "config.toml").read_text()
        assert b.own_sandbox and 'sandbox_mode = "workspace-write"' in cfg_b and "[sandbox_workspace_write]" in cfg_b and "danger" not in cfg_b


@case("Codex: config.toml is rewritten before every attempt, so an agent's edit (web search on) never carries over, and is counted")
def _():
    with tempfile.TemporaryDirectory() as d:
        login = fake_login(d, age_days=1)
        a = Codex({"model": "gpt-x", "effort": "low", "auth": "subscription", "auth_file": str(login)})
        st = Path(d) / "state"
        a.prepare(st)
        f = st / "codex" / "config.toml"
        clean = f.read_text()
        f.write_text(clean.replace('web_search = "disabled"', 'web_search = "live"'))     # what the Docker side's probe did
        a.prepare(st)                                                                     # the next attempt (a resume)
        assert f.read_text() == clean and a.config_edits == 1
        f.write_text(clean + '\n[mcp_servers.x]\ncommand = "evil"\n')                     # an edit in the last attempt
        note = a.cleanup(st)
        assert note.get("config_edited_by_agent") == 2
        c = Codex({"model": "gpt-x", "effort": "low", "auth": "subscription", "auth_file": str(login)})
        c.prepare(Path(d) / "state-c")
        c.prepare(Path(d) / "state-c")
        assert not getattr(c, "config_edits", 0) and "config_edited_by_agent" not in c.cleanup(Path(d) / "state-c")


@case("Antigravity: own sandbox off by default (Harbor's --dangerously-skip-permissions, no gateway); on with own_sandbox")
def _():
    from r2s.agents import Antigravity
    with tempfile.TemporaryDirectory() as d:
        tok = Path(d) / "tok"
        tok.write_text(json.dumps({"access_token": "x" * 40}))
        st = Path(d) / "trial" / "state"
        st.mkdir(parents=True)
        a = Antigravity({"model": "gemini-4-carbon-low", "token_file": str(tok)})
        env = a.prepare(st)
        cmd = " ".join(a.command("p", False))
        settings = json.loads((Path(d) / "trial" / "home" / ".gemini" / "antigravity-cli" / "settings.json").read_text())
        assert "--dangerously-skip-permissions" in cmd and "--sandbox" not in cmd and "R2S_GATEWAY" not in env
        assert settings["enableTerminalSandbox"] is False
        hooks = Path(d) / "trial" / "home" / ".gemini" / "config" / "hooks.json"
        hooks.write_text("{}")                                     # the agent removes the web-tool refusals ...
        a.prepare(st)                                              # ... the next attempt has them again, and it is counted
        assert "search_web" in hooks.read_text() and a.config_edits == 1
        st2 = Path(d) / "trial2" / "state"
        st2.mkdir(parents=True)
        b = Antigravity({"model": "m", "token_file": str(tok), "own_sandbox": True})
        env2 = b.prepare(st2)
        assert "--sandbox" in b.command("p", False) and "--dangerously-skip-permissions" not in b.command("p", False)
        assert env2.get("R2S_GATEWAY") == "1"


# ---------------- Claude Code subscription token ----------------

@case("Claude Code: subscription mode without a token gives a clear error and never reads the host login")
def _():
    with tempfile.TemporaryDirectory() as d:
        old = os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        try:
            a = ClaudeCode({"model": "m", "auth": "subscription", "token_file": str(Path(d) / "none")})
            try:
                a.prepare(Path(d) / "state")
                raise AssertionError("ran without a token")
            except RuntimeError as e:
                assert "claude setup-token" in str(e)
        finally:
            if old is not None:
                os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = old
        src = (ROOT / "r2s" / "agents.py").read_text()
        assert ".credentials.json" not in src


@case("Claude Code: subscription token from a file reaches the CLI as CLAUDE_CODE_OAUTH_TOKEN, with no API key")
def _():
    with tempfile.TemporaryDirectory() as d:
        tok = Path(d) / "tok"
        tok.write_text("DUMMY-SUBSCRIPTION-TOKEN\n")
        old = os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        try:
            env = ClaudeCode({"model": "m", "auth": "subscription", "token_file": str(tok)}).prepare(Path(d) / "state")
        finally:
            if old is not None:
                os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = old
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "DUMMY-SUBSCRIPTION-TOKEN" and "ANTHROPIC_API_KEY" not in env
        assert not any(p.is_file() for p in (Path(d) / "state").rglob("*"))        # nothing with the token is written to the trial


@case("Claude Code: bypassPermissions by default (as in Harbor and TB 4.1), web tools still denied, prompt after '--'")
def _():
    a = ClaudeCode({"model": "m", "auth": "subscription"})
    c = a.command("do the task", False)
    assert c[c.index("--permission-mode") + 1] == "bypassPermissions" and c[-2:] == ["--", "do the task"]
    assert {"WebSearch", "WebFetch"} <= set(c[c.index("--disallowedTools") + 1:c.index("--output-format")])
    assert ClaudeCode({"model": "m", "permission_mode": "auto"}).command("p", False).count("auto") == 1
    a.session = "abc"
    r = a.command("x", True)
    assert r[r.index("--resume") + 1] == "abc" and r[-2] == "--"


@case("Antigravity: its web, URL and browser tools are refused by a PreToolUse hook in the user-level hooks.json")
def _():
    import subprocess as sp
    from r2s.agents import Antigravity
    with tempfile.TemporaryDirectory() as d:
        tok = Path(d) / "tok"
        tok.write_text(json.dumps({"access_token": "x" * 40}))
        st = Path(d) / "trial" / "state"
        st.mkdir(parents=True)
        Antigravity({"model": "gemini-4-carbon-low", "token_file": str(tok)}).prepare(st)
        hooks = json.loads((Path(d) / "trial" / "home" / ".gemini" / "config" / "hooks.json").read_text())
        groups = hooks["r2s-no-web-tools"]["PreToolUse"]
        assert [g["matcher"] for g in groups] == ["search_web", "read_url_content", "search_marketplace", ".*browser.*"]
        import re as _re
        for name in ("search_web", "read_url_content", "open_browser_url", "browser_subagent", "capture_browser_screenshot",
                     "click_browser_pixel", "execute_browser_javascript", "read_browser_page", "search_marketplace"):
            assert any(_re.fullmatch(g["matcher"], name) for g in groups), name
        for name in ("run_command", "view_file", "write_to_file", "grep_search"):
            assert not any(_re.fullmatch(g["matcher"], name) for g in groups), name
        r = sp.run(["sh", "-c", groups[0]["hooks"][0]["command"]], input='{"toolCall": {"name": "search_web"}}', capture_output=True, text=True)
        assert r.returncode == 0 and json.loads(r.stdout)["decision"] == "deny"
        st2 = Path(d) / "trial2" / "state"
        st2.mkdir(parents=True)
        Antigravity({"model": "m", "token_file": str(tok), "deny_tools": []}).prepare(st2)
        assert not (Path(d) / "trial2" / "home" / ".gemini" / "config" / "hooks.json").exists()


@case("package record: every environment in work/ and home/, and preinstalled packages an agent replaced")
def _():
    from r2s import packages
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        locks = d / "locks"
        locks.mkdir()
        (locks / "py312.lock").write_text("numpy==2.5.5 \\\n    --hash=sha256:aa\nscipy==1.18.1\n")
        (locks / "blender-py311.lock").write_text("trimesh==5.2.2\n")
        def dist(env, name, ver, meta=True):
            p = d / env / f"{name}-{ver}.dist-info"
            p.mkdir(parents=True)
            if meta:
                (p / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n\nbody")
        t = d / "trial"
        dist("trial/home/.local/lib/python3.12/site-packages", "numpy", "2.6.0")          # shadows the image's numpy
        dist("trial/home/.local/lib/python3.12/site-packages", "scipy", "1.18.1")         # same as the image
        dist("trial/work/venv/lib/python3.12/site-packages", "torch", "2.9.0", meta=False)
        dist("trial/work/blib/lib/python3.11/site-packages", "trimesh", "5.0.0")
        r = packages.scan(t, locks)
        s = r["summary"]
        assert s["environments"] == 3 and s["packages"] == 4, s
        assert s["overrides"] == ["numpy 2.5.5 -> 2.6.0 (home/.local/lib/python3.12/site-packages)",
                                  "trimesh 5.2.2 -> 5.0.0 (work/blib/lib/python3.11/site-packages)"], s["overrides"]
        assert set(r["locks"]) == {"py312", "blender_py311"}
        assert any(e["packages"].get("torch") == "2.9.0" for e in r["environments"])
        assert packages.read_lock(locks / "py312.lock") == {"numpy": "2.5.5", "scipy": "1.18.1"}
        # agent-written metadata: a symlink is not followed (the folder name is used), a huge file is read only in part
        big = d / "huge.txt"
        big.write_text("Name: evil\nVersion: 9\n" + "x" * 300000)
        dl = d / "trial2/home/.local/lib/python3.12/site-packages/numpy-2.5.5.dist-info"
        dl.mkdir(parents=True)
        os.symlink(big, dl / "METADATA")
        dh = d / "trial2/home/.local/lib/python3.12/site-packages/scipy-1.18.1.dist-info"
        dh.mkdir()
        (dh / "METADATA").write_text("Metadata-Version: 2.1\n" + "y" * 300000 + "\nName: scipy\n")
        r2 = packages.scan(d / "trial2", locks)
        pk = r2["environments"][0]["packages"]
        assert pk == {"numpy": "2.5.5", "scipy": "1.18.1"}, pk
        assert packages.scan(d / "trial2", d / "no-locks")["locks"] == {}


@case("thread pools are sized to the container's CPU limit (agent and verifier), unless set explicitly")
def _():
    from r2s.trial import thread_env
    e = thread_env(16)
    assert e["OMP_NUM_THREADS"] == "16" and e["OPENBLAS_NUM_THREADS"] == "16" and e["MKL_NUM_THREADS"] == "16"
    assert thread_env(0)["OMP_NUM_THREADS"] == "1" and thread_env(None)["OMP_NUM_THREADS"] == "1"


@case("image locks: read out of the image once per image digest, copied into every trial, never failing a trial")
def _():
    from types import SimpleNamespace
    from r2s.trial import Trial
    calls = []
    class B:
        def image_digest(self, image): return "sha256:abc"
        def read_file(self, image, path):
            calls.append(path)
            return b"numpy==2.5.5\n" if path.endswith("py312.lock") else None
    with tempfile.TemporaryDirectory() as d:
        logs = []
        for i in range(3):
            t = SimpleNamespace(dir=Path(d) / "jobs" / "job" / f"t{i}", cfg={"image": "img"}, backend=B(), log=logs.append,
                                LOCK_NAMES=Trial.LOCK_NAMES)
            t.dir.mkdir(parents=True)
            Trial._image_locks(t)
            assert (t.dir / "image-locks" / "py312.lock").read_text() == "numpy==2.5.5\n"
            assert not (t.dir / "image-locks" / "blender-py311.lock").exists()
        assert len(calls) == 2, calls                       # two files, read once for all three trials
        class Bad(B):
            def image_digest(self, image): raise RuntimeError("daemon busy")
        t = SimpleNamespace(dir=Path(d) / "jobs" / "job" / "bad", cfg={"image": "img"}, backend=Bad(), log=logs.append,
                            LOCK_NAMES=Trial.LOCK_NAMES)
        t.dir.mkdir(parents=True)
        Trial._image_locks(t)                               # must not raise
        assert any("daemon busy" in x for x in logs) and not (t.dir / "image-locks").exists()


@case("prepare: a collected scene becomes a task; ground truth never in the model's input; unsafe records refused")
def _():
    import hashlib
    import r2s.prepare as P
    def fake_normalize(video, dst, kit, how, backend_name, image, log):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"normalised " + video.read_bytes())
    real = P.normalize
    P.normalize = fake_normalize
    try:
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            scene = d / "s"; (scene / "input").mkdir(parents=True)
            (scene / "input" / "IMG_0001.MOV").write_bytes(b"video")
            rec = {"scene_id": "test-s01", "input_video": "input/IMG_0001.MOV",
                   "queries": [{"query_id": "test-s01-q1", "what_to_measure": "the desk height in cm", "gt_value": 74, "gt_unit": "cm"},
                               {"query_id": "test-s01-q2", "metric_domain": "rigid_distance", "definition": "straight-line distance from A to B",
                                "point_a": "the left mug's handle", "point_b": "the lamp's base", "gt_value": 31.5, "gt_unit": "cm",
                                "error_bound": "5%"}]}
            (scene / "scene.json").write_text(json.dumps(rec))
            out = P.prepare(scene, out=d / "task")
            t = d / "task"
            assert out["measurements"] == 2 and out["scored_measurements"] == 2, out
            ins = (t / "instruction.md").read_text()
            assert "recreate every object and surface visible in the video as a 3D scene" in ins and "{RECONSTRUCTION_BOUND}" not in ins
            assert not re.search(r"\bbound\b|scope", ins, re.I)                              # no reconstruction bound left
            q = json.loads((t / "gt" / "queries.json").read_text())
            assert [x["id"] for x in q] == ["test-s01-q1", "test-s01-q2"] and q[0]["what_to_measure"] == "the desk height in cm"
            assert "A is the left mug's handle" in q[1]["what_to_measure"] and q[1]["error_bound"] == "5%" and q[0]["error_bound"] == "10%"
            assert q[1]["expected"] == 31.5 and q[1]["unit"] == "cm"
            assert sorted(p.name for p in (t / "input").iterdir()) == ["input.mp4"]      # the only thing the model sees
            assert not any("31.5" in p.read_text(errors="ignore") for p in (t / "input").iterdir())
            digest = hashlib.sha256((t / "input" / "input.mp4").read_bytes()).hexdigest()
            assert (t / "input.sha256").read_text() == f"{digest}  input/input.mp4\n"
            task = json.loads((t / "task.json").read_text())
            assert task["judge"]["queries"] == "gt/queries.json" and task["verifier"]["gt_dir"] == "gt" and task["input_dir"] == "input"
            assert task["source"]["inference_prompt_sha256"] == hashlib.sha256(ins.encode()).hexdigest()
            assert (t / "verifier" / "run.sh").is_file() and (t / "verifier" / "check_output.py").is_file()
            assert (t / "judge_prompt.md").read_text().count("{WHAT_TO_MEASURE}") >= 1
            def refused(**kw):
                try:
                    P.prepare(**kw)
                except SystemExit as e:
                    return str(e)
                return None
            assert "exists" in refused(scene_path=scene, out=d / "task")                    # no silent overwrite
            P.prepare(scene, out=d / "task", force=True)
            assert len(list(d.glob("task.replaced-*"))) == 1                                # the old one is kept
            bad = dict(rec, input_video="../../etc/passwd"); (scene / "scene.json").write_text(json.dumps(bad))
            assert "outside the scene folder" in refused(scene_path=scene, out=d / "t2")
            bad = dict(rec, scene_id="../x"); (scene / "scene.json").write_text(json.dumps(bad))
            assert "scene_id" in refused(scene_path=scene, out=d / "t3")
            bad = dict(rec, queries=[dict(rec["queries"][0], query_id="q/1")]); (scene / "scene.json").write_text(json.dumps(bad))
            assert "query id" in refused(scene_path=scene, out=d / "t4")
            assert not (d / "t2").exists() and not (d / "t3").exists() and not (d / "t4").exists()
            old = dict(rec, scope="the desk and everything on it"); (scene / "scene.json").write_text(json.dumps(old))
            P.prepare(scene, out=d / "t5")                                                   # an old scope field is ignored
            ins = (d / "t5" / "instruction.md").read_text()
            assert "the desk and everything on it" not in ins and not re.search(r"\bbound\b|scope", ins, re.I)
            assert "the desk and everything on it" not in "".join(f.read_text() for f in (d / "t5").rglob("*.json"))
    finally:
        P.normalize = real


@case("judge scoring: every gt_unit the data format allows (px, degC, percent) is scored, not refused")
def _():
    from r2s.judge import compare
    def ok(exp, unit, got, got_unit, bound="10%"):
        return compare({"id": "q", "expected": exp, "unit": unit, "error_bound": bound}, {"value": got, "unit": got_unit, "status": "ok"})
    assert ok(612.4, "px", 600.0, "px")["ok"] is True and ok(612.4, "px", 321.8, "px")["ok"] is False
    assert ok(48300, "px", 47000, "pixels")["ok"] is True
    assert ok(21.5, "degC", 21.0, "°C")["ok"] is True and ok(21.5, "degC", 30.0, "degC")["ok"] is False
    assert ok(40, "percent", 42, "%")["ok"] is True
    assert "mismatch" in ok(612.4, "px", 600.0, "mm")["why"]                      # pixels are not a length
    assert ok(612.4, "px ", 600.0, " PX", "abs:20")["ok"] is True                  # stray spaces and case: same unit, no crash
    assert ok(612.4, " px", 600.0, "px")["ok"] is True
    for u in ("mm", "cm", "m", "mL", "g", "kg", "degC", "deg", "px", "percent"):   # docs/data-format.md gt_unit list
        assert "unknown unit" not in str(ok(1.0, u, 1.0, u).get("why")), u


# ---------------- usage-limit messages ----------------

@case("usage-limit reset times are parsed (Codex and Claude Code forms)")
def _():
    n = datetime(2026, 12, 1, 1, 30)
    assert codex_reset("You've hit your usage limit. Upgrade to Pro or try again at 3:05 AM.", n) == datetime(2026, 12, 1, 3, 5)
    assert codex_reset("try again at 1:10 AM.", n) == datetime(2026, 12, 2, 1, 10)             # already past today: tomorrow
    assert codex_reset("usage limit, try again at Dec 3rd, 2026 9:15 AM", n) == datetime(2026, 12, 3, 9, 15)
    assert codex_reset("try again in 2 hours 5 minutes", n) == datetime(2026, 12, 1, 3, 35)
    assert (codex_reset("usage limit, no time given", n) - n).total_seconds() == 1800          # fallback: 30 minutes
    assert claude_reset("Claude AI usage limit reached|1796200000", n) == datetime.fromtimestamp(1796200000)
    assert claude_reset("You've hit your session limit · resets 6am", n) == datetime(2026, 12, 1, 6, 0)
    assert claude_reset("weekly limit reached, resets at 11:30 pm", n) == datetime(2026, 12, 1, 23, 30)
    # weekly limits name the day (the exact Fable 5.2 message of 2026-12-12); the zone is the host's here
    import time as _t
    la = _t.strftime("%Z") in ("PST", "PDT")
    w = claude_reset("You've hit your Fable limit · resets Dec 15, 2am (America/Los_Angeles). Switch to another model to continue.", n)
    assert w == datetime(2026, 12, 15, 2, 0) if la else w.date() in (datetime(2026, 12, 14).date(), datetime(2026, 12, 15).date())
    assert claude_reset("resets Jan 2, 9:30am", datetime(2026, 12, 30, 8, 0)) == datetime(2027, 1, 2, 9, 30)   # next year
    assert claude_reset("resets Dec 3 at 4pm", n) == datetime(2026, 12, 3, 16, 0)
    assert claude_reset("resets Jan 2, 2am", datetime(2026, 12, 31, 23, 0)) == datetime(2027, 1, 2, 2, 0)      # seen on Dec 31
    # a stated reset that has just passed (under a day ago) stays in the past, so the wait is short, not a year
    assert claude_reset("resets Dec 15, 2am", datetime(2026, 12, 15, 3, 0)) == datetime(2026, 12, 15, 2, 0)
    # a bare time with a zone: the day is chosen in that zone (on any host zone). At 16:00 Tokyo, "3pm" is tomorrow there.
    from zoneinfo import ZoneInfo
    tokyo = ZoneInfo("Asia/Tokyo")
    local = lambda y, mo, d, h: datetime(y, mo, d, h, 0, tzinfo=tokyo).astimezone().replace(tzinfo=None)   # noqa: E731
    assert claude_reset("resets 3pm (Asia/Tokyo)", local(2026, 12, 2, 16)) == local(2026, 12, 3, 15)
    assert claude_reset("resets 5pm (Asia/Tokyo)", local(2026, 12, 2, 16)) == local(2026, 12, 2, 17)


# ---------------- allow-list and secret scan ----------------

@case("allow-list matching: exact names, dot-suffixes, no look-alikes, no IP literals")
def _():
    allow = ["pypi.org", ".githubusercontent.com", "chatgpt.com", ".chatgpt.com"]
    assert host_allowed("pypi.org", allow) and host_allowed("PyPI.org.", allow)
    assert host_allowed("raw.githubusercontent.com", allow) and host_allowed("githubusercontent.com", allow)
    assert host_allowed("ab.chatgpt.com", allow)
    for bad in ("evilpypi.org", "pypi.org.evil.com", "notgithubusercontent.com", "chatgpt.com.evil.io", "example.com", ""):
        assert not host_allowed(bad, allow), bad
    assert is_ip_literal("1.2.3.4") and is_ip_literal("[::1]") and not is_ip_literal("pypi.org")


@case("secret scan counts token-shaped strings and ignores ordinary text")
def _():
    with tempfile.TemporaryDirectory() as d:
        f = "FAKE" * 8
        p = Path(d) / "log.txt"
        p.write_text(f"key=sk-ant-{f}0000\nbearer eyJ{f}.eyJ{f}.{f}\n\"refresh_token\": \"{f}\"\nplain text sk-short\n")
        q = Path(d) / "clean.txt"
        q.write_text("nothing here: task-id, skeleton, eyJust kidding\n")
        assert count_secrets([p]) == 3 and count_secrets([q]) == 0


# ---------------- judge scoring ----------------

@case("judge scoring: unit conversion, bounds, counts, missing, wrong kind, no expected value")
def _():
    from r2s.judge import compare, summarise
    q = lambda e, u, b="10%", g="g": {"id": "x", "group": g, "expected": e, "unit": u, "error_bound": b}   # noqa: E731
    assert compare(q(75, "cm", "5%"), {"value": 750, "unit": "mm", "status": "ok"})["ok"] is True
    assert compare(q(75, "cm", "5%"), {"value": 0.80, "unit": "m", "status": "ok"})["ok"] is False
    assert compare(q(2, "count", "exact"), {"value": 2, "unit": "objects", "status": "ok"})["ok"] is True
    assert compare(q(10, "count", "exact"), {"value": 11, "unit": "", "status": "ok"})["ok"] is False
    assert compare(q(0, "mm", "abs:5"), {"value": 0.3, "unit": "cm", "status": "ok"})["ok"] is True
    assert compare(q(0, "mm", "abs:5"), {"value": 1, "unit": "cm", "status": "ok"})["ok"] is False
    assert compare(q(30, "cm"), {"value": 3, "unit": "kg", "status": "ok"})["ok"] is False
    assert compare(q(30, "cm"), {"value": None, "unit": "cm", "status": "missing"})["ok"] is False
    assert compare(q(30, "cm"), {"value": "thirty", "unit": "cm"})["ok"] is False
    assert compare(q(30, "cm"), None)["ok"] is False
    assert compare(q(1, "m"), {"value": 1.1, "unit": "m", "status": "ok"})["ok"] is True              # exactly on the 10% bound
    assert compare(q(1, "m"), {"value": 1.1001, "unit": "m", "status": "ok"})["ok"] is False
    assert compare(q(1, "m"), {"value": 1.0, "unit": "m", "status": "invalid"})["ok"] is False
    assert compare(q(0.75, "m", "exact"), {"value": 1.0, "unit": "m", "status": "ok"})["ok"] is False
    for bad in ({"value": float("nan"), "unit": "", "status": "ok"}, {"value": float("inf"), "unit": "", "status": "ok"}, {"value": 1, "unit": ""}):
        assert compare(q(1, "count", "exact"), bad).get("malformed") is True and compare(q(1, "count", "exact"), bad)["ok"] is False
    assert compare(q(None, "cm"), {"value": 12, "unit": "cm", "status": "ok"})["ok"] is None
    rows = [dict(compare(q(1, "m", g="a"), {"value": 1, "unit": "m", "status": "ok"}), id="1"), dict(compare(q(1, "m", g="a"), {"value": 2, "unit": "m", "status": "ok"}), id="2"),
            dict(compare(q(1, "m", g="b"), {"value": 1, "unit": "m", "status": "ok"}), id="3")]
    s = summarise(rows)
    assert s["measurements_correct"] == 2 and s["groups"] == {"a": False, "b": True} and s["scene_pass"] is False


@case("judge image pin: full IDs only, an unreadable ID is refused, a stale .sif hash is caught, Docker starts from the ID")
def _():
    import hashlib
    from r2s.backends import ApptainerBackend
    from r2s.judge import judge_image, norm_id, same_id
    h = "ab" * 32
    assert norm_id(h) == h and norm_id("sha256:" + h.upper()) == h and norm_id(" sha256:" + h + "\n") == h
    assert norm_id(h[:12]) is None and norm_id("unknown") is None and norm_id("unpacked-unknown") is None and norm_id(None) is None
    assert same_id(h, "sha256:" + h) and not same_id("unknown", "unknown") and not same_id(None, None) and not same_id(h, "cd" * 32)

    def refused(*a):
        try:
            judge_image(*a)
        except RuntimeError as e:
            return str(e)
        return None
    with tempfile.TemporaryDirectory() as d:
        sif = Path(d) / "judge.sif"
        sif.write_bytes(b"image A")
        real, old = hashlib.sha256(b"image A").hexdigest(), hashlib.sha256(b"image before").hexdigest()
        side = Path(str(sif) + ".sha256")
        side.write_text(old + "\n")                    # a stale cached hash, newer than the file (as after `cp -p`)
        ap = ApptainerBackend()
        assert ap.image_digest(str(sif)) == old        # the cache alone would report the old image
        assert judge_image(ap, "apptainer", str(sif), None) == (str(sif), old)
        assert refused(ap, "apptainer", str(sif), old)           # the pin is checked against a fresh hash ...
        assert judge_image(ap, "apptainer", str(sif), "sha256:" + real) == (str(sif), real)
        assert side.read_text().strip() == real                  # ... and the stale cache is put right
        assert "full image ID" in refused(ap, "apptainer", str(sif), real[:12])
        assert refused(ap, "apptainer", d, real)                 # an unpacked folder cannot be pinned
        # unpinned, but the ID cannot be read (a folder with no .sif.sha256): refused at the start, not "all pending"
        assert "cannot read the ID" in refused(ap, "apptainer", d, None)
        Path(d + ".sif.sha256").write_text(real + "\n")         # its .sif's hash next to it: usable unpinned
        try:
            assert judge_image(ap, "apptainer", d, None) == (d, real)
        finally:
            Path(d + ".sif.sha256").unlink()

    class FakeDocker:
        def __init__(self, digest):
            self.digest = digest

        def image_digest(self, image):
            return self.digest
    assert judge_image(FakeDocker("sha256:" + h), "docker", "r2s-base:0.3.1", None) == ("sha256:" + h, "sha256:" + h)
    assert judge_image(FakeDocker("sha256:" + h), "docker", "r2s-base:0.3.1", h) == ("sha256:" + h, "sha256:" + h)
    assert "cannot read the ID" in refused(FakeDocker("unknown"), "docker", "r2s-base:0.3.1", None)
    assert refused(FakeDocker("unknown"), "docker", "r2s-base:0.3.1", h) and refused(FakeDocker("sha256:" + "cd" * 32), "docker", "x", h)


@case("leak check looks for token values only, not account identifiers")
def _():
    from r2s.agents import _token_values, find_values
    login = {"auth_mode": "chatgpt", "tokens": {"access_token": "A" * 40, "refresh_token": "R" * 40, "account_id": "0" * 36},
             "OPENAI_API_KEY": "K" * 40, "last_refresh": "2026-11-24T16:22:18.000000000Z"}
    vals = set(_token_values(login))
    assert vals == {"A" * 40, "R" * 40, "K" * 40}
    with tempfile.TemporaryDirectory() as d:
        a, b = Path(d) / "session.jsonl", Path(d) / "leak.log"
        a.write_text("account " + "0" * 36)
        b.write_text("oops " + "R" * 40)
        hits = find_values([a, b], list(vals))
        assert [Path(h["file"]).name for h in hits] == ["leak.log"]


class _FakeGpus:
    """A fake machine for cli.pick_gpu and friends. gpus: {index: [MB in use, {pid: True if ours else False}]}."""
    def __init__(self, cli, rows, faulty=(), on_hold=None):
        self.cli, self.faulty, self.on_hold = cli, set(faulty), on_hold
        self.gpus = {i: [used, {i * 100 + k: False for k in range(n)}] for i, used, n in rows}
        self.checked, self.holders, self.smi_down = [], [], False

    def smi(self, cmd, **k):
        from types import SimpleNamespace
        if self.smi_down:
            raise OSError("no nvidia-smi")
        if cmd[1].startswith("--query-gpu="):
            assert cmd[1] == "--query-gpu=index,uuid,memory.used"
            out = "".join(f"{i}, GPU-{i:04d}, {g[0]}\n" for i, g in self.gpus.items())
        else:
            assert cmd[1] == "--query-compute-apps=gpu_uuid,pid"
            out = "".join(f"GPU-{i:04d}, {pid}\n" for i, g in self.gpus.items() for pid in g[1])
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    def health(self, idx):
        self.checked.append(idx)
        return idx not in self.faulty

    def owner(self, pid):
        for g in self.gpus.values():
            if pid in g[1]:
                return g[1][pid]
        return None

    def hold(self, idx):
        machine, pid = self, 90000 + len(self.holders)

        class Holder:
            def kill(self):
                if pid in machine.gpus[idx][1]:
                    del machine.gpus[idx][1][pid]
                    machine.gpus[idx][0] -= 500

            def wait(self, timeout=None):
                return 0
        self.gpus[idx][0] += 500
        self.gpus[idx][1][pid] = True
        self.holders.append(idx)
        if self.on_hold:
            self.on_hold(self, idx)
        return Holder()

    def join(self, idx, mb=30000):          # another user's job starts on this GPU
        self.gpus[idx][0] += mb
        self.gpus[idx][1][70000 + idx] = False


def _with_fake_gpus(rows, body, faulty=(), env=None, on_hold=None, quiet=0):
    """Run body(pick, cli, machine) where pick() is cli.pick_gpu on a fake machine.
    rows: (index, MB in use, number of other users' compute processes on the card)."""
    from r2s import cli
    keep = (cli.subprocess.run, cli.gpu_healthy, cli._owner_is_me, cli._start_holder, cli.SETTLE_S, cli.QUIET_S, dict(os.environ))
    m = _FakeGpus(cli, rows, faulty, on_hold)
    try:
        cli.subprocess.run, cli.gpu_healthy, cli._owner_is_me, cli._start_holder, cli.SETTLE_S, cli.QUIET_S = m.smi, m.health, m.owner, m.hold, 0, quiet
        cli._UNHEALTHY.clear()
        cli._EMPTY_SINCE.clear()
        os.environ.pop("R2S_SKIP_GPUS", None)
        os.environ.update(env or {})
        with tempfile.TemporaryDirectory() as d:
            try:
                body(lambda: cli.pick_gpu(d), cli, m)
            finally:
                cli.release_gpus()
    finally:
        cli.subprocess.run, cli.gpu_healthy, cli._owner_is_me, cli._start_holder, cli.SETTLE_S, cli.QUIET_S = keep[:6]
        cli._UNHEALTHY.clear()
        cli._EMPTY_SINCE.clear()
        os.environ.clear()
        os.environ.update(keep[6])


@case("GPU picking: only fully empty GPUs, one trial each; a faulty or skipped GPU is never used")
def _():
    rows = [(0, 70000, 1), (1, 300, 0), (2, 1, 0), (3, 4, 0), (4, 2500, 1)]

    def body(pick, cli, m):
        assert pick() == "3"          # GPU 2 has the least memory in use but is faulty; GPU 3 is next
        assert pick() == ""           # GPU 1 is skipped by the environment, GPU 3 is taken, the rest are in use
    _with_fake_gpus(rows, body, faulty={2}, env={"R2S_SKIP_GPUS": "1"})

    def body2(pick, cli, m):
        assert [pick(), pick(), pick()] == ["3", "1", ""]
        assert m.holders == [3, 1] and len(cli._GPU_HOLDERS) == 2      # each GPU we took is marked as in use
        assert cli.empty_gpus() == [2]                                 # so it no longer looks empty to anyone
    _with_fake_gpus(rows, body2, faulty={2})


@case("GPU picking: a GPU that anyone uses in part is never taken, however much memory it has free")
def _():
    def never(pick, cli, m):
        assert pick() == "" and m.checked == [] and m.holders == []    # a GPU in use is not even touched
    # 5 Dec 2026 on this server: every card in use, some with 30 to 40 GB free
    _with_fake_gpus([(0, 69468, 1), (5, 40000, 1), (6, 49405, 2), (7, 47683, 2)], never)
    # a small job of another user: a process is listed although little memory is in use
    _with_fake_gpus([(4, 180, 1)], never)
    # memory in use although no process is listed (a job inside another container)
    _with_fake_gpus([(4, 900, 0)], never)
    # the settings that used to allow sharing no longer exist: neither a host.json nor these variables change it
    _with_fake_gpus([(7, 20000, 1)], never, env={"R2S_GPU_SHARE_MIN_FREE_MB": "30000", "R2S_GPU_SHARE_MAX_TRIALS": "2"})

    def empty_one(pick, cli, m):
        assert cli.empty_gpus() == [1] and [pick(), pick()] == ["1", ""]
    _with_fake_gpus([(0, 69468, 1), (1, 3, 0), (7, 20000, 1)], empty_one)

    def no_tool(pick, cli, m):        # nvidia-smi missing: no GPU, no crash
        m.smi_down = True
        assert cli.gpu_table() is None and cli.empty_gpus() == [] and pick() == "" and cli.only_ours(1) is None
    _with_fake_gpus([(1, 3, 0)], no_tool)


@case("GPU picking: a faulty GPU is checked once and then left alone for ten minutes, and its lock is given back")
def _():
    def body(pick, cli, m):
        assert [pick(), pick(), pick()] == ["", "", ""] and m.checked == [2]
        assert cli._GPU_LOCKS == [] and m.holders == []
        cli._UNHEALTHY[2] -= 601      # ten minutes later it is looked at again
        assert pick() == "" and m.checked == [2, 2]
    _with_fake_gpus([(2, 1, 0), (6, 60000, 2)], body, faulty={2})


@case("GPU picking: when another user starts on the GPU in the same moment, it is given back")
def _():
    def raced(pick, cli, m):          # what happened to IMG_6990 on GPU 4 on 5 Dec 2026
        assert pick() == "" and m.holders == [4]
        assert cli._GPU_LOCKS == [] and cli._GPU_HOLDERS == []
        assert list(m.gpus[4][1].values()) == [False]                  # our marker is gone, their job remains
    _with_fake_gpus([(4, 1, 0)], raced, on_hold=lambda m, idx: m.join(idx))

    def raced_then_next(pick, cli, m):                                 # the next empty GPU is taken instead
        assert pick() == "5" and m.holders == [4, 5] and len(cli._GPU_HOLDERS) == 1
    _with_fake_gpus([(4, 1, 0), (5, 2, 0)], raced_then_next, on_hold=lambda m, idx: m.join(idx) if idx == 4 else None)

    def no_marker(pick, cli, m):      # the marker cannot start (no CUDA library): the GPU must still be empty afterwards
        cli._start_holder = lambda idx: None
        assert pick() == "4" and cli._GPU_HOLDERS == []
    _with_fake_gpus([(4, 1, 0)], no_marker)


@case("GPU picking: a GPU is taken only after it has been empty for five minutes at every look")
def _():
    from types import SimpleNamespace
    import time as real_time

    def body(pick, cli, m):
        clock = {"t": 1000.0}
        keep = cli.time
        cli.time = SimpleNamespace(time=lambda: clock["t"], sleep=lambda s: None, strftime=real_time.strftime)
        try:
            # what another user's jobs on GPUs 4 and 5 did on 5 Dec: one ends, the card shows empty for about two
            # minutes, and the next one appears on it
            picks = []
            for _ in range(11):                    # 110 s of looking every 10 s: still too early
                picks.append(pick())
                clock["t"] += 10
            assert picks == [""] * 11 and m.holders == [] and m.checked == []
            m.join(4)                              # their next job arrives: the count starts again when it is gone
            assert pick() == ""
            del m.gpus[4][1][70004]
            m.gpus[4][0] = 1
            for _ in range(30):                    # empty at every look for 300 s
                assert pick() == ""
                clock["t"] += 10
            assert pick() == "4" and m.holders == [4]
        finally:
            cli.time = keep
    _with_fake_gpus([(4, 1, 0), (3, 70000, 1)], body, quiet=300)

    def smi_gap(pick, cli, m):                     # nvidia-smi not answering once also restarts the count
        clock = {"t": 0.0}
        keep = cli.time
        cli.time = SimpleNamespace(time=lambda: clock["t"], sleep=lambda s: None, strftime=real_time.strftime)
        try:
            assert pick() == ""
            clock["t"] += 290
            m.smi_down = True
            assert pick() == ""
            m.smi_down = False
            clock["t"] += 20
            assert pick() == ""                    # 310 s after the first look, but only 0 s without a break
            clock["t"] += 300
            assert pick() == "4"
        finally:
            cli.time = keep
    _with_fake_gpus([(4, 1, 0)], smi_gap, quiet=300)


@case("GPU ownership: ours alone, shared with someone, memory nobody explains, processes that just ended")
def _():
    def body(pick, cli, m):
        assert cli.only_ours(1) is True                                # empty
        m.gpus[1] = [18000, {11: True, 12: True}]
        assert cli.only_ours(1) is True                                # our renders
        m.gpus[1][1][13] = False
        assert cli.only_ours(1) is False                               # someone else joined
        m.gpus[1] = [18000, {}]
        assert cli.only_ours(1) is False                               # memory in use, no process listed
        m.gpus[1] = [200, {}]
        assert cli.only_ours(1) is True
        assert cli.only_ours(9) is None                                # no such GPU
    _with_fake_gpus([(1, 3, 0)], body)


@case("GPU after a long pause: kept while it is still ours alone, given back and replaced when someone else is on it")
def _():
    from types import SimpleNamespace

    def trial(d, gpu):
        t = SimpleNamespace(cfg={"gpu": gpu}, dir=Path(d) / "job" / "t1", _abort=None, lines=[], cfg_path=Path(d) / "trial.json")
        t.log = t.lines.append
        return t

    def still_ours(pick, cli, m):
        assert pick() == "3"
        with tempfile.TemporaryDirectory() as d:
            t = trial(d, "3")
            cli.keep_gpu_empty(t)
            assert t.cfg["gpu"] == "3" and t.lines == [] and len(cli._GPU_LOCKS) == 1 and len(cli._GPU_HOLDERS) == 1
    _with_fake_gpus([(3, 1, 0), (5, 2, 0)], still_ours)

    def taken(pick, cli, m):                       # someone started on GPU 3 during the pause; GPU 5 is empty
        assert pick() == "3"
        m.join(3)
        with tempfile.TemporaryDirectory() as d:
            t = trial(d, "3")
            cli.keep_gpu_empty(t)
            assert t.cfg["gpu"] == "5" and json.loads(t.cfg_path.read_text())["gpu"] == "5" and len(t.lines) == 2
            assert len(cli._GPU_LOCKS) == 1 and len(cli._GPU_HOLDERS) == 1 and list(m.gpus[3][1].values()) == [False]
    _with_fake_gpus([(3, 1, 0), (5, 2, 0)], taken)

    def nothing_empty(pick, cli, m):               # no empty GPU: it waits, and a stop request ends the wait
        with tempfile.TemporaryDirectory() as d:
            t = trial(d, "3")
            keep_sleep = cli.time.sleep
            cli.time.sleep = lambda s: setattr(t, "_abort", "aborted")
            try:
                cli.keep_gpu_empty(t)
            finally:
                cli.time.sleep = keep_sleep
            assert t.cfg["gpu"] == "3" and t._abort == "aborted" and cli._GPU_LOCKS == []
    _with_fake_gpus([(3, 30000, 1)], nothing_empty)


@case("GPU during a long limit wait: given back before it, an empty one chosen again after it")
def _():
    from types import SimpleNamespace

    def body(pick, cli, m):
        assert pick() == "3" and len(cli._GPU_LOCKS) == 1 and len(cli._GPU_HOLDERS) == 1
        with tempfile.TemporaryDirectory() as d:
            t = SimpleNamespace(cfg={"gpu": "3"}, dir=Path(d) / "job" / "t1", _abort=None, lines=[], cfg_path=Path(d) / "trial.json")
            t.log = t.lines.append
            cli.release_gpu_for_wait(t)
            assert t.cfg["gpu"] == "" and t.cfg["gpu_released"] == "3" and cli._GPU_LOCKS == [] and cli._GPU_HOLDERS == []
            assert json.loads(t.cfg_path.read_text())["gpu"] == ""
            m.join(3)                              # someone took GPU 3 during the wait; GPU 5 is empty
            cli.keep_gpu_empty(t)
            assert t.cfg["gpu"] == "5" and "gpu_released" not in t.cfg and len(cli._GPU_LOCKS) == 1 and len(cli._GPU_HOLDERS) == 1
            assert json.loads(t.cfg_path.read_text())["gpu"] == "5"
    _with_fake_gpus([(3, 1, 0), (5, 2, 0)], body)


@case("GPU guard: a run is stopped, with a note, when someone else lands on its GPU; not on one odd reading")
def _():
    from types import SimpleNamespace

    def run_guard(cli, m, d, script, rounds=8):
        """Drive the guard's loop by hand: script[i] runs before check i."""
        t = SimpleNamespace(cfg={"gpu": "3"}, dir=Path(d), _abort=None, lines=[])
        t.log = t.lines.append
        keep = (cli.time.sleep, cli.threading.Thread)
        step = {"n": 0}

        def fake_sleep(s):
            if step["n"] >= rounds:
                raise SystemExit
            if step["n"] < len(script) and script[step["n"]]:
                script[step["n"]]()
            step["n"] += 1

        class Inline:
            def __init__(self, target, daemon):
                self.target = target

            def start(self):
                try:
                    self.target()
                except SystemExit:
                    pass
        cli.time.sleep, cli.threading.Thread = fake_sleep, Inline
        try:
            cli.guard_gpu(t, every=0)
        finally:
            cli.time.sleep, cli.threading.Thread = keep
        return t

    def joined(pick, cli, m):
        assert pick() == "3"
        with tempfile.TemporaryDirectory() as d:
            t = run_guard(cli, m, d, [None, None, lambda: m.join(3)])
            assert t._abort == "aborted" and (Path(d) / "gpu-vacated").exists() and len(t.lines) == 1
    _with_fake_gpus([(3, 1, 0)], joined)

    def quiet(pick, cli, m):                       # nobody joins: never stopped
        assert pick() == "3"
        with tempfile.TemporaryDirectory() as d:
            t = run_guard(cli, m, d, [])
            assert t._abort is None and not (Path(d) / "gpu-vacated").exists()
    _with_fake_gpus([(3, 1, 0)], quiet)

    def one_odd_reading(pick, cli, m):             # a single bad reading, then normal again: not stopped
        assert pick() == "3"
        with tempfile.TemporaryDirectory() as d:
            t = run_guard(cli, m, d, [lambda: m.join(3), lambda: (m.gpus[3][1].pop(70003), m.gpus[3].__setitem__(0, 500))])
            assert t._abort is None
    _with_fake_gpus([(3, 1, 0)], one_odd_reading)

    def smi_down(pick, cli, m):                    # nvidia-smi not answering is not a reason to stop a run
        assert pick() == "3"
        with tempfile.TemporaryDirectory() as d:
            t = run_guard(cli, m, d, [lambda: setattr(m, "smi_down", True)])
            assert t._abort is None
    _with_fake_gpus([(3, 1, 0)], smi_down)


# ---------------- judge: an output with nothing to measure scores 0, not pending ----------------

@case("Judge: empty output or no scene file is 0 on every question; never collected is refused; a scene is judged")
def _():
    from r2s.judge import compare, nothing_to_measure
    with tempfile.TemporaryDirectory() as d:
        t, out = Path(d) / "t", Path(d) / "t" / "artifacts" / "output"
        t.mkdir()
        try:                                               # collection never ran: ours, refused
            nothing_to_measure(t, out)
            raise AssertionError("not refused")
        except RuntimeError:
            pass
        (t / "artifacts.manifest.json").write_text("{}")   # collection ran, agent left nothing
        assert nothing_to_measure(t, out) == "output/ is empty"
        out.mkdir(parents=True)
        assert nothing_to_measure(t, out) == "output/ is empty"
        (out / "NOTES.md").write_text("notes")
        (out / "manifest.json").write_text(json.dumps({"scene_file": "scene.blend"}))
        assert "no scene file" in nothing_to_measure(t, out)
        assert nothing_to_measure(t, out, scene_task=False) is None          # a non-scene task: any file will do
        (out / "scene.blend").write_bytes(b"not really a blend")   # present but maybe corrupt: the judge decides
        assert nothing_to_measure(t, out) is None
        (out / "manifest.json").write_text("not json")
        assert nothing_to_measure(t, out) is None
        (out / "scene.blend").unlink(); (out / "x.glb").write_bytes(b"glb")
        assert nothing_to_measure(t, out) is None
        c = compare({"id": "q", "expected": 4.0, "unit": "cm"}, {"status": "missing", "value": None})
        assert c["ok"] is False


# ---------------- output-format check: units and bbox_m shape ----------------

@case("Output check: units other than meters and a bbox_m not shaped {min, max} are errors")
def _():
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_output", ROOT.parent / "tools" / "check_output.py")
    co = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(co)
    ok = {"min": [0, 0, 0], "max": [1, 2, 3.5]}
    assert co.bbox_ok(ok) and co.bbox_ok({"min": [1, 1, 1], "max": [1, 1, 1]})
    for bad in ([[0, 0, 0], [1, 1, 1]], {"min": [0, 0], "max": [1, 1, 1]}, {"min": [2, 0, 0], "max": [1, 1, 1]},
                {"min": [0, 0, float("nan")], "max": [1, 1, 1]}, {"min": [0, 0, "0"], "max": [1, 1, 1]},
                {"max": [1, 1, 1]}, {"min": [True, 0, 0], "max": [1, 1, 1]}, None):
        assert not co.bbox_ok(bad), bad
    with tempfile.TemporaryDirectory() as d:
        def errs(units, bbox):
            man = {"scene_file": "s.glb", "units": units, "origin": "o", "n_frames": 1, "fps": 30, "up_axis": "Z",
                   "video_frame_0_scene_frame": 0,
                   "entities": [{"id": "a", "name": "a", "description": "", "parent": None, "scene_path": "a", "type": "rigid",
                                 "material": "wood", "mass_kg": 1, "density_kg_m3": 1, "bbox_m": bbox}]}
            (Path(d) / "manifest.json").write_text(json.dumps(man))
            return [m for m in co.check(d).errors if "units" in m or "bbox_m is not" in m]
        assert errs("m", ok) == [] and errs("Meters", ok) == [] and errs(" metre ", ok) == []
        assert len(errs("cm", ok)) == 1 and len(errs(1.0, ok)) == 1
        assert len(errs("m", [[0, 0, 0], [1, 1, 1]])) == 1


# ---------------- output-format check: glTF nodes named by path ----------------

try:
    import trimesh  # noqa: F401
except ImportError:
    trimesh = None
    print("SKIP output check glTF path tests: trimesh not installed")

if trimesh is not None:
    @case("Output check: a glTF node may be named by a path that agrees with the hierarchy; a contradicting path fails")
    def _():
        import importlib.util
        spec = importlib.util.spec_from_file_location("check_output", ROOT.parent / "tools" / "check_output.py")
        co = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(co)
        with tempfile.TemporaryDirectory() as d:
            s = trimesh.Scene()
            s.add_geometry(trimesh.creation.box((0.5, 0.5, 0.2)), node_name="sink", geom_name="g_sink")
            s.add_geometry(trimesh.creation.box((0.1, 0.1, 0.05)), node_name="sink_drain_flange", geom_name="g_flange",
                           parent_node_name="sink")
            s.add_geometry(trimesh.creation.box((1.0, 1.0, 1.0)), node_name="table", geom_name="g_table")
            (Path(d) / "scene.glb").write_bytes(s.export(file_type="glb"))

            def run(paths):
                rep = co.Report()
                ents = [{"id": f"e{i}", "scene_path": p} for i, p in enumerate(paths)]
                co.resolve_scene(Path(d), {"scene_file": "scene.glb", "entities": ents}, rep)
                return rep
            good = run(["table", "sink_drain_flange", "/table", "/sink", "/sink/sink_drain_flange",
                        "sink/sink_drain_flange", "/world/sink/sink_drain_flange"])
            assert not good.errors, good.errors
            assert good.info["entities_resolved"] == 7 and good.info["gltf_nodes_named_by_path"] == 5, good.info
            for bad in ("/table/sink_drain_flange", "/sink/nope", "/", "", "/sink_drain_flange/sink", ["sink"], None):
                rep = run(["table", bad])
                assert rep.errors and "1 scene_path(s) do not resolve" in rep.errors[0], (bad, rep.errors)



# ---------------- disk stops are ours, never the model's (Bryan, 2026-12-15) ----------------

def _mini_task(d):
    td = Path(d) / "task"
    (td / "input").mkdir(parents=True)
    (td / "instruction.md").write_text("do it")
    (td / "judge_prompt.md").write_text("measure {QUERY}")
    (td / "gt").mkdir()
    (td / "gt" / "queries.json").write_text(json.dumps([{"id": "q1", "phrase": "x", "expected": 2.0, "unit": "cm"},
                                                        {"id": "q2", "phrase": "y", "expected": 5.0, "unit": "cm"}]))
    (td / "task.json").write_text(json.dumps({"id": "mini", "instruction": "instruction.md", "limits": {"disk_mb": 5},
                                              "judge": {"prompt": "judge_prompt.md", "queries": "gt/queries.json"}}))
    return td


def _mini_trial(d, exit_reason, name="trial"):
    from r2s.trial import Trial
    img = Path(d) / "img.sif"
    img.write_bytes(b"not an image")
    t = Trial(Path(d) / name, {"trial_id": name, "task_dir": str(Path(d) / "task"), "agent": "fake", "agent_cfg": {},
                               "image": str(img), "backend": "apptainer", "gpu": ""})
    (t.dir / "logs").mkdir()
    t.status["exit_reason"] = exit_reason
    t._save_status()
    return t


@case("Disk: a run stopped for disk (its limit or a nearly full shared disk) is not scored; a finished run is")
def _():
    from r2s.trial import DISK_STOPS, RESUMABLE_EXITS, DEFAULT_LIMITS
    from r2s.prepare import LIMITS
    assert DEFAULT_LIMITS["disk_mb"] >= 100000 and LIMITS["disk_mb"] >= 100000
    assert set(DISK_STOPS) == {"disk_limit", "host_disk_low"} and set(DISK_STOPS) <= set(RESUMABLE_EXITS)
    with tempfile.TemporaryDirectory() as d:
        _mini_task(d)
        verdict = {"state": "scored", "score": 0.25, "all_pass": False}
        for reason, word in (("disk_limit", "--disk-mb"), ("host_disk_low", "shared disk")):
            t = _mini_trial(d, reason, name=reason)
            row = t.finish({"files": [], "bytes": 0, "skipped": 0}, verdict)
            assert row["state"] == "pending" and row["score"] is None and row["all_pass"] is None, row
            assert row["provisional"]["score"] == 0.25 and word in row["provisional"]["why"], row["provisional"]
            assert row["agent_errored"] is True and row["exit_reason"] == reason
        row = _mini_trial(d, "ok", name="ok").finish({"files": [], "bytes": 0, "skipped": 0}, verdict)
        assert row["state"] == "scored" and row["score"] == 0.25 and row["provisional"] is None, row


@case("Disk: the judge judges nothing and scores nothing for a run stopped for disk; resume refuses a limit still exceeded")
def _():
    import argparse
    from r2s.cli import cmd_resume
    from r2s.judge import run_judges
    with tempfile.TemporaryDirectory() as d:
        _mini_task(d)
        t = _mini_trial(d, "disk_limit")
        out = run_judges(t.dir, "fake", {})
        assert [m["pending"] for m in out["measurements"]] == [True, True], out["measurements"]
        assert all("stopped for disk" in m["why"] for m in out["measurements"])
        assert out["summary"]["accuracy"] is None and out["summary"]["pending"] == ["q1", "q2"]
        assert not [p for p in (t.dir / "judge").rglob("*") if p.is_dir() and p.name in ("q1", "q2")], "a judge was started"
        (t.dir / "work").mkdir()
        (t.dir / "work" / "big.bin").write_bytes(b"\0" * (3 << 20))
        t.status["state"] = "done"
        t._save_status()
        (t.dir / "result.json").write_text(json.dumps({"exit_reason": "disk_limit"}))
        try:
            cmd_resume(argparse.Namespace(trial_dir=str(t.dir), disk_mb=2, continue_agent=False, gpu=None, gpu_wait=0,
                                          message=""))
            raise AssertionError("resumed while still over the new limit")
        except SystemExit as e:
            assert "--disk-mb" in str(e), e
        assert json.loads((t.dir / "trial.json").read_text())["limits"]["disk_mb"] == 2


@case("Model weights: the runner checks every finished trial and records what it finds, without touching the score")
def _():
    from r2s.weights import audit, check
    verdict = {"state": "scored", "score": 0.25, "all_pass": False}
    with tempfile.TemporaryDirectory() as d:
        _mini_task(d)
        clean = _mini_trial(d, "ok", name="clean")
        (clean.dir / "work" / "sparse").mkdir(parents=True)
        (clean.dir / "work" / "sparse" / "points3D.bin").write_bytes(b"\0" * (6 << 20))       # COLMAP's own output, not a model
        row = clean.finish({"files": [], "bytes": 0, "skipped": 0}, verdict)
        assert row["weights"] == {"flagged": False, "files": 0, "mb": 0, "refused_model_hosts": {}}, row["weights"]
        t = _mini_trial(d, "ok", name="weights")
        for f in ("work/dl/weights.bin", "home/net.safetensors", "artifacts/output/copy.pt", "home/small.pt"):
            (t.dir / f).parent.mkdir(parents=True, exist_ok=True)
            (t.dir / f).write_bytes(b"\0" * ((1 if "small" in f else 6) << 20))
        (t.dir / "net").mkdir(exist_ok=True)
        (t.dir / "net" / "egress.jsonl").write_text("\n".join([json.dumps({"verdict": "deny", "host": "huggingface.co"}), "not json",
                                                               json.dumps({"verdict": "allow", "host": "pypi.org"}), json.dumps({"verdict": "deny"})]))
        row = t.finish({"files": [], "bytes": 0, "skipped": 0}, verdict)
        assert row["score"] == 0.25 and row["state"] == "scored", row
        assert row["weights"]["flagged"] is True and row["weights"]["files"] == 2, row["weights"]
        assert row["weights"]["refused_model_hosts"] == {"huggingface.co": 1}, row["weights"]
        full = json.loads((t.dir / "weights.json").read_text())
        assert sorted(f["file"] for f in full["weight_files"]) == ["home/net.safetensors", "work/dl/weights.bin"], full
        assert len(audit(t.dir)["weight_files"]) == 3                                         # by hand: artifacts/ too
        assert check(t.dir, out=Path(d) / "no" / "such" / "folder.json")["flagged"] is None    # a failing check never raises


ok = sum(1 for _, good, _ in results if good)
for name, good, why in results:
    print(("PASS " if good else "FAIL ") + name + ("" if good else f"   [{why}]"))
print(f"{ok} of {len(results)} unit tests passed")
(ROOT / "tests" / "results-units.json").write_text(json.dumps([{"test": n, "ok": g, "why": w} for n, g, w in results], indent=1))
sys.exit(0 if ok == len(results) else 1)
