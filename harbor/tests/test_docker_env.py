"""Unit tests for r2s_harbor.docker_env, docker_watchdog and the sidecar wrapper that need no Docker: compose
hardening, tar extraction that skips bad members, GPU picking and locks, the watchdog's clean-up, the nftables rules
the wrapper writes, and that the Harbor code we build on still looks the way we expect (version drift).

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_docker_env.py
"""
import asyncio
import inspect
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent / "r2s_harbor"
sys.path.insert(0, str(HERE.parent))
from r2s_harbor import docker_env as de  # noqa: E402

results = []


def case(fn):
    try:
        fn()
        results.append((fn.__name__, True, ""))
    except Exception as e:                                  # noqa: BLE001
        results.append((fn.__name__, False, f"{type(e).__name__}: {e}"))
    return fn


@case
def t_harden_compose_pids_and_gpu_ids():
    c = {"services": {"main": {"cpus": 16.0, "deploy": {"resources": {"reservations": {
        "devices": [{"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}]}}}}}}
    out = de.harden_compose(c, 16384, ["5"])
    m = out["services"]["main"]
    assert m["pids_limit"] == 16384 and m["cpus"] == 16.0
    assert m["deploy"]["resources"]["reservations"]["devices"] == [{"driver": "nvidia", "device_ids": ["5"], "capabilities": ["gpu"]}]
    out = de.harden_compose({"services": {"main": {}}}, 512, None)
    assert out["services"]["main"] == {"pids_limit": 512, "environment": {"PIP_NO_CACHE_DIR": "1"}}
    out = de.harden_compose({"services": {"main": {}}}, 512, None, quota_mb=1000)
    assert out["services"]["main"] == {"pids_limit": 512, "storage_opt": {"size": "1000M"},
                                   "environment": {"PIP_NO_CACHE_DIR": "1"}}


@case
def t_disk_checks_come_sooner_near_the_limit():
    assert de.next_check_s(40000, 0, 30) == 30            # far from the limit: the cap
    assert de.next_check_s(1000, 0, 30) == 1.0            # 1 GB of headroom at 1 GB/s
    assert de.next_check_s(1000, 990, 30) == 1.0          # never below 1 s
    assert de.next_check_s(20000, 5000, 30) == 15.0
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "a").write_bytes(b"x" * (3 << 20))
        assert 2.9 < de.du_mb([d]) < 3.2


@case
def t_kill_command_stops_then_kills_and_spares_session_1():
    k = de.KILL_ALL_BUT_KEEPALIVE
    assert "for sig in STOP KILL" in k and '!= 1 ]' in k and '!= \"$me\"' in k and "kill -9 -1" not in k


def _tar(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, kind, data in members:
            ti = tarfile.TarInfo(name)
            if kind == "file":
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            elif kind == "symlink":
                ti.type, ti.linkname = tarfile.SYMTYPE, data
                tf.addfile(ti)
            elif kind == "fifo":
                ti.type = tarfile.FIFOTYPE
                tf.addfile(ti)
            elif kind == "dir":
                ti.type, ti.mode = tarfile.DIRTYPE, 0o755
                tf.addfile(ti)
    buf.seek(0)
    return buf


@case
def t_tar_bad_members_skipped_rest_kept():
    # the bad members come FIRST: with Harbor's collection (and docker cp) everything after them was lost
    tar = _tar([("./link_out", "symlink", "../../../etc/passwd"), ("./abs_link", "symlink", "/etc/passwd"),
                ("../evil.txt", "file", b"x"), ("./pipe", "fifo", None), ("./sub", "dir", None),
                ("./sub/a.txt", "file", b"aaa"), ("./scene.blend", "file", b"B" * 1000), ("./inside", "symlink", "sub/a.txt")])
    with tempfile.TemporaryDirectory() as d:
        n, skipped = de.extract_tar_stream(tar, Path(d) / "out")
        out = Path(d) / "out"
        assert (out / "sub" / "a.txt").read_bytes() == b"aaa" and (out / "scene.blend").stat().st_size == 1000
        assert (out / "inside").is_symlink() and (out / "inside").read_bytes() == b"aaa"
        names = sorted(s.split(":")[0] for s in skipped)
        assert names == ["../evil.txt", "./abs_link", "./link_out", "./pipe"], skipped
        assert not (Path(d) / "evil.txt").exists() and not (out / "link_out").exists() and not (out / "pipe").exists()


@case
def t_tar_from_a_process_stream():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "src"
        (src / "output").mkdir(parents=True)
        (src / "output" / "render.mp4").write_bytes(os.urandom(300_000))
        os.symlink("/etc", src / "output" / "escape")
        p = subprocess.Popen(["tar", "-C", str(src / "output"), "-cf", "-", "."], stdout=subprocess.PIPE)
        n, skipped = de.extract_tar_stream(p.stdout, Path(d) / "dst")
        p.wait()
        assert (Path(d) / "dst" / "render.mp4").read_bytes() == (src / "output" / "render.mp4").read_bytes()
        assert [s.split(":")[0] for s in skipped] == ["./escape"], skipped


def _table(rows):
    return lambda: dict(rows)


@case
def t_gpu_pick_empty_only_and_locked_once():
    async def go(lock_dir):
        rows = {"0": (30000, 1), "1": (2, 0), "2": (3, 0), "3": (900, 0)}      # 0 busy, 3 has memory in use
        a, b, c = de.GpuLocks(lock_dir), de.GpuLocks(lock_dir), de.GpuLocks(lock_dir)
        ga = await de.pick_gpus(1, a, quiet_s=0, wait_s=1, max_used_mb=500, table=_table(rows))
        gb = await de.pick_gpus(1, b, quiet_s=0, wait_s=1, max_used_mb=500, table=_table(rows))
        assert ga == ["1"] and gb == ["2"], (ga, gb)
        try:
            await de.pick_gpus(1, c, quiet_s=0, wait_s=0, max_used_mb=500, table=_table(rows))
            raise AssertionError("a third trial got a card")
        except RuntimeError as e:
            assert "no 1 empty GPU" in str(e)
        a.release()
        assert await de.pick_gpus(1, c, quiet_s=0, wait_s=1, max_used_mb=500, table=_table(rows)) == ["1"]
        b.release(), c.release()
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(go(Path(d)))


@case
def t_gpu_busy_at_second_look_not_taken():
    async def go(lock_dir):
        looks = [{"0": (2, 0), "1": (2, 0)}, {"0": (2, 0), "1": (8000, 1)}]      # card 1 taken between the looks
        lk = de.GpuLocks(lock_dir)
        it = iter(looks + [looks[-1]] * 10)
        got = await de.pick_gpus(1, lk, quiet_s=0, wait_s=1, max_used_mb=500, table=lambda: next(it))
        assert got == ["0"], got
        lk.release()
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(go(Path(d)))


@case
def t_watchdog_removes_project_after_harbor_dies():
    with tempfile.TemporaryDirectory() as d:
        log = Path(d) / "calls.jsonl"
        fake = Path(d) / "fake-docker"
        fake.write_text("#!/usr/bin/env python3\nimport json,sys\n"
                        f"open({str(log)!r},'a').write(json.dumps(sys.argv[1:])+'\\n')\n"
                        "a=sys.argv[1:]\n"
                        "if a[:1]==['ps']: print('c1\\nc2')\n"
                        "if a[:2]==['network','ls']: print('n1')\n")
        fake.chmod(0o755)
        harbor = subprocess.Popen(["sleep", "30"])
        w = subprocess.Popen([sys.executable, "-I", str(PKG / "docker_watchdog.py"), str(harbor.pid), "trial-xyz", str(fake)],
                             env={**os.environ, "R2S_HARBOR_WATCHDOG_S": "0.2"}, stdout=subprocess.PIPE, text=True)
        time.sleep(1)
        assert w.poll() is None and not log.exists()                # nothing done while Harbor lives
        harbor.kill(), harbor.wait()
        out, _ = w.communicate(timeout=20)
        calls = [json.loads(x) for x in log.read_text().splitlines()]
        flt = ["--filter", "label=com.docker.compose.project=trial-xyz"]
        assert calls == [["ps", "-aq", *flt], ["rm", "-f", "c1", "c2"], ["network", "ls", "-q", *flt], ["network", "rm", "n1"]], calls
        assert "removed 2 container(s), 1 network(s)" in out


def _policy(mode, *hosts):
    with tempfile.TemporaryDirectory() as d:
        stub = Path(d) / "harbor-policy"
        stub.write_text(f"#!/bin/sh\necho \"harbor $*\" >> {d}/calls\n")
        stub.chmod(0o755)
        nft = Path(d) / "nft"
        nft.write_text(f"#!/bin/sh\necho \"nft $*\" >> {d}/calls\nif [ \"$1\" = --file ]; then cat >> {d}/rules; fi\n")
        nft.chmod(0o755)
        gost = Path(d) / "gost"
        gost.write_text(f"#!/bin/sh\necho \"gost $*\" >> {d}/calls\n")
        gost.chmod(0o755)
        r = subprocess.run(["sh", str(PKG / "sidecar" / "network-policy"), mode, *hosts], capture_output=True, text=True,
                           env={"PATH": f"{d}:/usr/bin:/bin", "R2S_HARBOR_POLICY": str(stub), "R2S_GOST": str(gost),
                                "R2S_DNS_CONF": f"{d}/gost-dns.yaml"})   # own path: a live sidecar's gost on this host must not match
        assert r.returncode == 0, r.stderr
        calls = [c.replace(d, "<tmp>") for c in (Path(d) / "calls").read_text().splitlines()]
        rules = (Path(d) / "rules").read_text() if (Path(d) / "rules").exists() else ""
        return calls, rules


@case
def t_sidecar_wrapper_rules_per_mode():
    calls, rules = _policy("deny-all")
    assert calls[0] == "harbor deny-all" and calls[1] == "nft --file -"
    assert "ip protocol icmp drop" in rules and "ip daddr 127.0.0.11 drop" in rules and "th dport { 53, 5353 } drop" in rules
    assert "meta mark 114514 accept" in rules
    assert "redirect" not in rules and "dns_filter" not in rules
    calls, rules = _policy("allow", "pypi.org", "*.github.com")
    assert calls[0] == "harbor allow pypi.org *.github.com"
    assert "gost -C <tmp>/gost-dns.yaml" in calls                          # the DNS filter is started
    assert "ip protocol icmp drop" in rules and "dport 53" not in rules
    assert "type nat hook output priority -150" in rules and "meta mark 114514 return" in rules
    assert "ip daddr 127.0.0.11 meta l4proto { tcp, udp } redirect to :5353" in rules
    assert "ip daddr 127.0.0.11 drop" in rules                             # anything not redirected still dropped
    calls, rules = _policy("allow-all")
    assert calls == ["harbor allow-all", "nft delete table inet r2s_strict"] and rules == ""
    calls, rules = _policy("show")
    assert calls == ["harbor show"] and rules == ""


@case
def t_harbor_code_we_build_on_is_unchanged():
    """Fails if a Harbor upgrade moved what the plug-in overrides or what the wrapper relies on."""
    from harbor.environments.docker import EGRESS_CONTROL_SIDECAR_CONTEXT_PATH
    from harbor.environments.docker.docker import DockerEnvironment
    for name in ("_ensure_egress_control_sidecar_image_built", "_write_resources_compose_file", "start", "stop",
                 "exec", "download_dir", "_run_docker_compose_command", "_compose_exec", "_engine_cmd"):
        assert hasattr(DockerEnvironment, name), name
    pol = (EGRESS_CONTROL_SIDECAR_CONTEXT_PATH / "bin" / "network-policy").read_text()
    assert "GOST_MARK=114514" in pol and "ip protocol icmp accept" in pol and "deny-all)" in pol
    df = (EGRESS_CONTROL_SIDECAR_CONTEXT_PATH / "Dockerfile").read_text()
    assert "/usr/local/bin/network-policy" in df
    src = inspect.getsource(DockerEnvironment._apply_network_policy)
    assert '"network-policy"' in src and '"deny-all"' in src
    # the DNS filter reads Harbor's allow-list file with Harbor's gost binary and mark
    assert "ALLOWLIST=/opt/egress-sidecar/allowlist.txt" in pol
    assert "gogost/gost" in df and "/bin/gost" in (EGRESS_CONTROL_SIDECAR_CONTEXT_PATH / "entrypoint.sh").read_text()
    assert "so_mark: 114514" in (EGRESS_CONTROL_SIDECAR_CONTEXT_PATH / "gost.yaml").read_text()
    ours = (PKG / "sidecar" / "gost-dns.yaml").read_text()
    assert "so_mark: 114514" in ours and "/opt/egress-sidecar/allowlist.txt" in ours and "whitelist: true" in ours
    # leftovers are stopped before Harbor's switch, not after
    mine = inspect.getsource(de.SaferDockerEnvironment._apply_network_policy)
    assert mine.index("KILL_ALL_BUT_KEEPALIVE") < mine.index("super()._apply_network_policy")
    assert de.SaferDockerOptions(gpu="auto", pids_limit="4096").pids_limit == 4096


ok = sum(1 for _, g, _ in results if g)
for n, g, w in results:
    print(("PASS " if g else "FAIL ") + n + ("" if g else f"   [{w}]"))
print(f"{ok} of {len(results)} passed")
sys.exit(0 if ok == len(results) else 1)
