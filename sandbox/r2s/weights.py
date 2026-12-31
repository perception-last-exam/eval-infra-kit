"""Looks for pretrained model weights in a finished trial (model downloads are not allowed, Bryan 2026-12-12).

Run by the runner at the end of every trial (trial.py), by our Harbor back end before it deletes a container's files
(harbor/r2s_harbor/env.py) and by harbor/to_r2s_trial.py on trials other people send. By hand: tools/weight_audit.py.
"""
import glob
import json
import os
import re

EXT = ('.safetensors', '.ckpt', '.pt', '.pth', '.onnx', '.tflite', '.gguf', '.h5', '.pb', '.mlmodel', '.engine')
CACHE = re.compile(r'(huggingface/hub|torch/hub/checkpoints|\.cache/clip|\.cache/torch/sentence_transformers|ultralytics|insightface/models)/', re.I)
WEIGHT_BIN = re.compile(r'(pytorch_model|model|weights?|ckpt|checkpoint|encoder|decoder)[^/]*\.bin$')
MODEL_HOSTS = re.compile(r'(^|\.)(huggingface\.co|hf\.co)$|githubusercontent\.com$|^download\.pytorch\.org$|^dl\.fbaipublicfiles\.com$', re.I)
SKIP_DIRS = {'proc', 'sys', 'dev'}


def audit(trial, min_mb=5.0, skip=()):
    """Files that look like model weights under `trial` and the model hosts its egress logs refused. `skip`: top-level folders to leave out."""
    trial, found, attempts = str(trial), [], {}
    for dp, dn, fn in os.walk(trial):
        dn[:] = [d for d in dn if d not in SKIP_DIRS and not (dp == trial and d in skip)]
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
    # the native runner's log, and the ones our Harbor back end keeps per container
    for ep in [os.path.join(trial, 'net', 'egress.jsonl')] + sorted(glob.glob(os.path.join(glob.escape(trial), 'env-*', 'egress.jsonl'))):
        if not os.path.isfile(ep):
            continue
        for line in open(ep, errors='replace'):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            h = str(e.get('host') or '') if isinstance(e, dict) else ''
            if h and e.get('verdict') == 'deny' and MODEL_HOSTS.search(h):
                attempts[h] = attempts.get(h, 0) + 1
    return {'trial': trial, 'weight_files': sorted(found, key=lambda x: -x['mb']), 'refused_model_hosts': attempts}


def check(trial, out=None, extra=(), skip=()):
    """The runner's call at the end of a trial: audits `trial` and the folders in `extra`, writes the full report to `out` and
    returns a short summary for the result row. It never changes a score and never fails a run: a person reads what it flags."""
    try:
        r = audit(trial, skip=skip)
        for name, d in extra:
            r['weight_files'] += [{**f, 'file': f"{name}/{f['file']}"} for f in audit(d)['weight_files']]
        r['weight_files'].sort(key=lambda x: -x['mb'])
        if out:
            with open(out, 'w') as f:
                json.dump(r, f, indent=1)
        return {'flagged': bool(r['weight_files'] or r['refused_model_hosts']), 'files': len(r['weight_files']),
                'mb': round(sum(x['mb'] for x in r['weight_files']), 1), 'refused_model_hosts': r['refused_model_hosts']}
    except Exception as e:                                     # noqa: BLE001
        return {'flagged': None, 'error': f'{type(e).__name__}: {e}'}
