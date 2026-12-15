#!/usr/bin/env python3
"""Keep a small CUDA context open on one GPU, so that nvidia-smi shows the card as in use.

A reconstruction run uses its GPU only now and then (the first hour is often all CPU work), and a card that
shows 1 MB in use looks free to everyone else on the server. This marks it as taken for as long as the run
lives. It holds a few hundred MB and does no work.

  tools/gpu_hold.py --gpu 0 --while-pid 12345     ends when that process ends
  tools/gpu_hold.py --gpu 0                        ends when its standard input closes

The sandbox starts one by itself for every run that gets a GPU with --gpu auto (r2s/cli.py); this command is
for marking the GPU of a run that was started before that existed.
"""
import argparse
import ctypes
import os
import select
import sys
import time


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gpu", required=True)
    ap.add_argument("--while-pid", type=int, default=0)
    a = ap.parse_args()
    os.environ["CUDA_VISIBLE_DEVICES"] = str(a.gpu)
    cuda = ctypes.CDLL("libcuda.so.1")
    dev, ctx = ctypes.c_int(), ctypes.c_void_p()
    if cuda.cuInit(0) != 0 or cuda.cuDeviceGet(ctypes.byref(dev), 0) != 0 or cuda.cuCtxCreate_v2(ctypes.byref(ctx), 0, dev) != 0:
        sys.exit(3)
    print("held", flush=True)
    while True:
        if a.while_pid:
            try:
                os.kill(a.while_pid, 0)
            except OSError:
                break
            time.sleep(5)
        else:
            ready, _, _ = select.select([sys.stdin], [], [], 5)
            if ready and sys.stdin.buffer.read1(4096) == b"":
                break


if __name__ == "__main__":
    main()
