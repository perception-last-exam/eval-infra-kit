"""--ek gpu=auto in r2s_harbor.env: picks only an empty GPU through r2s's picker, keeps that trial's lock and marker,
and gives back only its own. No real GPU is touched (the GPU table is faked).

  PYTHONPATH=harbor <harbor venv>/bin/python harbor/tests/test_env_gpu.py
"""
import asyncio
import logging
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

KIT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(KIT / "harbor"))
sys.path.insert(0, str(KIT / "sandbox"))
from r2s import cli as C  # noqa: E402
import r2s_harbor.env as ENV  # noqa: E402

TABLE = [(5, 3, []), (6, 40000, [12345])]        # GPU 5 empty, GPU 6 busy (someone's process)
C.gpu_table = lambda: TABLE
C.gpu_healthy = lambda idx: True
C._start_holder = lambda idx: SimpleNamespace(idx=idx, stopped=False)
stopped = []
C._stop_holder = lambda h: stopped.append(h.idx)
C.only_ours = lambda idx: True
C.QUIET_S = 0
C.SETTLE_S = 0


def fake_env():
    e = SimpleNamespace(_scratch_root=Path(tempfile.mkdtemp()), logger=logging.getLogger("t"), options=SimpleNamespace(gpu="auto"),
                        _effective_gpus=1)
    e._pick_gpu = ENV.ApptainerEnvironment._pick_gpu.__get__(e)
    e._release_gpu = ENV.ApptainerEnvironment._release_gpu.__get__(e)
    e._gpu = ENV.ApptainerEnvironment._gpu.__get__(e)
    return e


async def two():
    a, b = fake_env(), fake_env()
    b._scratch_root = a._scratch_root                     # same lock folder, as for trials of one job
    await a._pick_gpu()
    import os
    os.environ["R2S_HARBOR_GPU_WAIT_S"] = "1"
    try:
        await b._pick_gpu()
        second = "picked " + b._gpu()
    except RuntimeError as e:
        second = "refused: " + str(e)[:40]
    return a, b, second


a, b, second = asyncio.new_event_loop().run_until_complete(two())
checks = {
    "first trial gets the empty GPU 5, never the busy GPU 6": a._gpu() == "5",
    "second trial does not get GPU 5 too (lock held)": second.startswith("refused"),
    "the trial keeps its own lock and marker": a._gpu_lock is not None and a._gpu_holder is not None and not C._GPU_LOCKS and not C._GPU_HOLDERS,
}
a._release_gpu()
checks["release gives back only its own marker"] = stopped == [5] and a._gpu_lock is None
bad = 0
for k, v in checks.items():
    print(("PASS " if v else "FAIL ") + k)
    bad += not v
sys.exit(1 if bad else 0)
