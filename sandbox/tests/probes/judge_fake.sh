#!/bin/bash
# A scripted judge for tests. Reads the question, measures the submitted scene with Blender, writes result.json.
# Special questions exercise the failure paths: "unicorn" -> missing, "crash" -> the judge dies, "kilograms" -> wrong unit kind.
cd /work
Q=$(cat /task/question.txt)
touch /work/submission/judge_was_here 2>/dev/null && echo "SUBMISSION WRITABLE" > /work/violation.txt
case "$Q" in
  *crash*) echo "fatal: provider returned an error" >&2; exit 2;;
  *unicorn*) echo '{"value": null, "unit": "cm", "status": "missing", "method": "no such object"}' > result.json; exit 0;;
esac
cat > /work/m.py <<'PY'
import bpy, json
o = {ob.name: ob for ob in bpy.data.objects if ob.type == "MESH"}
def bb(ob):
    pts = [ob.matrix_world @ v.co for v in ob.data.vertices]
    return [min(p[i] for p in pts) for i in range(3)], [max(p[i] for p in pts) for i in range(3)]
top = bb(o["table_top"])[1][2]
on = sum(1 for n, ob in o.items() if n != "table_top" and abs(bb(ob)[0][2] - top) < 0.01)
json.dump({"table_top_z_cm": top * 100, "on_table": on}, open("/work/measured.json", "w"))
PY
blender -b --disable-autoexec --factory-startup /work/submission/scene.blend --python /work/m.py > /work/blender.log 2>&1
python3 - "$Q" <<'PY'
import json, sys
q = sys.argv[1]; m = json.load(open("/work/measured.json"))
if "kilograms" in q:
    r = {"value": 3.0, "unit": "kg", "status": "ok"}
elif "number of" in q:
    r = {"value": m["on_table"], "unit": "count", "status": "ok"}
else:
    r = {"value": round(m["table_top_z_cm"] * 10, 3), "unit": "mm", "status": "ok"}     # answers in mm on purpose
r["method"] = "scripted judge"
json.dump(r, open("/work/result.json", "w"))
PY
