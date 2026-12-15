#!/usr/bin/env python3
"""Look for pretrained model weights in finished trials (model downloads are not allowed, Bryan 2026-12-12).

The network blocks the usual weight hosts (Hugging Face, GitHub release files and LFS objects, download.pytorch.org),
but a package from PyPI can still carry weights. This reads a trial folder only (nothing is run):
  - files that look like model weights: .safetensors .ckpt .pt .pth .onnx .tflite .gguf .h5 .pb .mlmodel .engine,
    and .bin files over 20 MB, anywhere in the trial (work, home caches, artifacts), at least --min-mb in size;
  - weight caches by folder name (huggingface/hub, torch/hub/checkpoints, .cache/clip and similar);
  - requests the egress proxy refused to model hosts (net/egress.jsonl), which show an attempt.

  tools/weight_audit.py jobs/<job>/<trial> [<trial> ...] [--json] [--min-mb 5]
Exit status 1 when anything is found, so a batch script can flag the trial.
"""
import argparse, json, os, re, sys

EXT = ('.safetensors', '.ckpt', '.pt', '.pth', '.onnx', '.tflite', '.gguf', '.h5', '.pb', '.mlmodel', '.engine')
CACHE = re.compile(r'(huggingface/hub|torch/hub/checkpoints|\.cache/clip|\.cache/torch/sentence_transformers|ultralytics|insightface/models)/', re.I)
WEIGHT_BIN = re.compile(r'(pytorch_model|model|weights?|ckpt|checkpoint|encoder|decoder)[^/]*\\.bin$')
MODEL_HOSTS = re.compile(r'(^|\.)(huggingface\.co|hf\.co)$|githubusercontent\.com$|^download\.pytorch\.org$|^dl\.fbaipublicfiles\.com$', re.I)
SKIP_DIRS = {'proc', 'sys', 'dev'}


def audit(trial, min_mb):
    found, attempts = [], {}
    for dp, dn, fn in os.walk(trial):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in fn:
            p = os.path.join(dp, f)
            try:
                if os.path.islink(p):
                    continue
                size = os.path.getsize(p)
            except OSError:
                continue
            rel = os.path.relpath(p, trial)
            low = f.lower()
            # .bin only with a weight-style name: COLMAP's images.bin / points3D.bin / cameras.bin are reconstructions
            weight = (low.endswith(EXT) and size >= min_mb * 1e6) or (WEIGHT_BIN.search(low) and size >= min_mb * 1e6) \
                or (CACHE.search(rel + '/') and size >= min_mb * 1e6)
            if weight and '/site-packages/' in rel and not CACHE.search(rel):
                # a library's own small data files are not models; keep only large ones
                weight = size >= 50e6
            if weight:
                found.append({'file': rel, 'mb': round(size / 1e6, 1)})
    ep = os.path.join(trial, 'net', 'egress.jsonl')
    if os.path.exists(ep):
        for line in open(ep, errors='replace'):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            h = e.get('host', '')
            if e.get('verdict') == 'deny' and MODEL_HOSTS.search(h):
                attempts[h] = attempts.get(h, 0) + 1
    return {'trial': trial, 'weight_files': sorted(found, key=lambda x: -x['mb']), 'refused_model_hosts': attempts}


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
