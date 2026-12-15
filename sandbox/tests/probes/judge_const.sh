#!/bin/bash
# A scripted judge that always answers "1 object", for the judge-image tests (no Blender, no GPU, no model).
echo '{"value": 1, "unit": "count", "status": "ok", "method": "constant"}' > /work/result.json
