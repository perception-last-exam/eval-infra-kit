#!/usr/bin/env python3
"""Look for pretrained model weights in finished trials (model downloads are not allowed, Bryan 2026-12-12).

The network blocks the usual weight hosts (Hugging Face, GitHub release files and LFS objects, download.pytorch.org),
but a package from PyPI can still carry weights. This reads a trial folder only (nothing is run):
  - files that look like model weights: .safetensors .ckpt .pt .pth .onnx .tflite .gguf .h5 .pb .mlmodel .engine,
    and .bin files with a weight-style name, anywhere in the trial (work, home caches, artifacts), at least --min-mb in size;
  - weight caches by folder name (huggingface/hub, torch/hub/checkpoints, .cache/clip and similar);
  - requests the egress proxy refused to model hosts (net/egress.jsonl, env-*/egress.jsonl), which show an attempt.

The runner does this by itself at the end of every trial (r2s/weights.py): `weights` in result.json, weights.json in full.

  tools/weight_audit.py jobs/<job>/<trial> [<trial> ...] [--json] [--min-mb 5]
Exit status 1 when anything is found, so a batch script can flag the trial.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from r2s.weights import audit  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('trials', nargs='+')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--min-mb', type=float, default=5.0)
    a = ap.parse_args()
    rows = [audit(t, a.min_mb) for t in a.trials]
    if a.json:
        print(json.dumps(rows, indent=1))
    else:
        for r in rows:
            w, h = r['weight_files'], r['refused_model_hosts']
            print(f"{r['trial']}: {len(w)} weight-like files ({sum(x['mb'] for x in w):.0f} MB); refused model-host requests: {sum(h.values())} {h or ''}")
            for x in w[:10]:
                print(f"    {x['mb']:>8.1f} MB  {x['file']}")
    sys.exit(1 if any(r['weight_files'] or r['refused_model_hosts'] for r in rows) else 0)


if __name__ == '__main__':
    main()
