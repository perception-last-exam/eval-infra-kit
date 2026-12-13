#!/usr/bin/env python3
"""Where every trial of a job stands. Read-only.

  python3 ops/recon_status.py gemini4neon            one line per trial
  python3 ops/recon_status.py gemini4neon -v         plus the last commands of each running trial
"""
import os
import json
import sys
import time
from pathlib import Path

# The sandbox folder these runs live in: $R2S_HOME, or ../sandbox next to this folder.
ROOT = Path(os.environ.get("R2S_HOME") or Path(__file__).resolve().parent.parent / "sandbox")


def alive(pid):
    return bool(pid) and Path(f"/proc/{pid}").exists()


def last_events(log, n=3):
    out = []
    try:
        lines = log.read_text(errors="replace").splitlines()[-400:]
    except OSError:
        return out
    for line in lines:
        if not line.startswith("{"):
            continue
        try:
            s = json.loads(line).get("step_update") or {}
        except ValueError:
            continue
        if s.get("step_type") == "tool" and s.get("state") in ("ACTIVE", "DONE", "ERROR"):
            p = (s.get("tool_info") or {}).get("parameters") or {}
            what = p.get("CommandLine") or p.get("TargetFile") or p.get("AbsolutePath") or ""
            out.append(f"{s['state']:6s} {s.get('tool_name', ''):14s} {str(what)[:110]!r}")
    return out[-n:]


def main():
    job = sys.argv[1] if len(sys.argv) > 1 else "gemini4neon"
    verbose = "-v" in sys.argv
    base = ROOT / "jobs" / job
    rows = []
    for d in sorted(p for p in base.iterdir() if (p / "trial.json").exists()):
        st = json.loads((d / "status.json").read_text()) if (d / "status.json").exists() else {}
        state = st.get("state", "created")
        runner = alive(st.get("runner_pid"))
        if state in ("running", "waiting_for_limit") and not runner:
            state += " BUT RUNNER IS GONE"
        logs = sorted((d / "logs").glob("agent-*.jsonl"), key=lambda p: int(p.stem.split("-")[1])) if (d / "logs").exists() else []
        idle = f"{(time.time() - logs[-1].stat().st_mtime) / 60:.0f} min" if logs else "-"
        hb = {}
        try:
            hb = json.loads((d / "heartbeat").read_text())
        except (OSError, ValueError):
            pass
        active = (hb.get("active_s") if state.startswith("running") and hb else st.get("active_s", 0)) or 0
        res = {}
        if (d / "result.json").exists():
            res = json.loads((d / "result.json").read_text())
        out = d / "work" / "output"
        have = [n for n, g in (("scene", "*.blend"), ("manifest", "manifest.json"), ("camera", "camera.json"), ("render", "render.mp4"))
                if any(out.glob(g))] if out.exists() else []
        extra = f"wakes {st['wake']}" if state.startswith("waiting") and st.get("wake") else ""
        if res:
            extra = f"result: {res.get('state')} score {res.get('score')} exit {res.get('exit_reason')}"
        rows.append((d.name, state, len(st.get("attempts", [])), f"{active / 3600:.2f} h", f"{hb.get('disk_mb', '-')} MB", idle, ",".join(have) or "-", extra))
        if verbose and state.startswith("running") and logs:
            rows.append(("", "", "", "", "", "", "", "\n      " + "\n      ".join(last_events(logs[-1]))))
    head = ("trial", "state", "tries", "active", "disk", "last event", "outputs so far", "")
    w = [max(len(str(r[i])) for r in rows + [head]) for i in range(7)]
    for r in [head] + rows:
        print("  ".join(str(r[i]).ljust(w[i]) for i in range(7)) + "  " + str(r[7]))


if __name__ == "__main__":
    main()
