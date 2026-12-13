"""Compare what was measured in the submitted scene with the private ground truth."""
import json
import math
import re
import sys
from pathlib import Path

measured_p, gt_p, sub, out_p = sys.argv[1], sys.argv[2], Path(sys.argv[3]), sys.argv[4]
gt = json.load(open(gt_p))
try:
    objs = json.load(open(measured_p))["objects"]
except (OSError, ValueError, KeyError):
    objs = {}
rel, ab = gt["tolerance_rel"], gt["tolerance_abs_m"]


def value(m):
    k = m["kind"]
    if k == "size":
        o = objs[m["object"]]
        return o["max"][m["axis"]] - o["min"][m["axis"]]
    if k == "max_z":
        return objs[m["object"]]["max"][2]
    if k == "gap_z":
        return objs[m["object"]]["min"][2] - objs[m["below"]]["max"][2]
    if k == "centre_xy_distance":
        a, b = objs[m["a"]], objs[m["b"]]
        ca = [(a["min"][i] + a["max"][i]) / 2 for i in range(2)]
        cb = [(b["min"][i] + b["max"][i]) / 2 for i in range(2)]
        return math.dist(ca, cb)
    raise KeyError(k)


rows = []
for m in gt["measurements"]:
    row = {"id": m["id"], "expected": m["expected"], "got": None, "ok": False}
    try:
        got = value(m)
        row["got"] = round(got, 5)
        row["ok"] = abs(got - m["expected"]) <= max(ab, rel * abs(m["expected"]))
    except (KeyError, TypeError):
        row["why"] = "object missing from the scene"      # a missing object counts as wrong
    rows.append(row)

for f in gt["files"]:
    row = {"id": f["id"], "ok": False}
    p = sub / f["path"]
    try:
        if p.is_symlink() or not p.is_file():
            row["why"] = "file missing"
        elif f["kind"] == "render":
            from PIL import Image, ImageStat
            im = Image.open(p).convert("RGB")
            spread = max(ImageStat.Stat(im).stddev)
            row.update(got=[im.size[0], im.size[1], round(spread, 1)], ok=list(im.size) == f["size"] and spread > 3)
        elif f["kind"] == "manifest":
            names = {o.get("name") for o in json.loads(p.read_text())["objects"]}
            row.update(got=sorted(n for n in names if isinstance(n, str)), ok=set(f["names"]) <= names)
        elif f["kind"] == "notes":
            row["ok"] = bool(re.search(r"\d+\.\d+(\.\d+)?", p.read_text(errors="replace")))
    except Exception as e:                                  # unreadable or malformed counts as wrong
        row["why"] = f"{type(e).__name__}"
    rows.append(row)

passed = sum(r["ok"] for r in rows)
json.dump({"state": "scored", "score": round(passed / len(rows), 4), "all_pass": passed == len(rows),
           "passed": passed, "total": len(rows), "measurements": rows}, open(out_p, "w"), indent=1)
print(f"scored {passed}/{len(rows)}")
