# Examples

One scene from start to finish: what a collector hands in, and the task `r2s prepare` makes from it. Use it to see
the formats, or to try the whole flow on a real video. It is an example, not part of any benchmark.

| Folder | What it is |
|---|---|
| `collected-scene/demo-yuzhou-s01/` | A scene as a collector hands it in: `scene.json` (scope, 5 measurements with ground truth) and `thumbnail.jpg`. A demo record (`"demo": true`) from the first collection round. |
| `prepared-task/demo-yuzhou-s01-any/` | What `python -m r2s prepare ../examples/collected-scene/demo-yuzhou-s01` wrote: `instruction.md` (the inference prompt with this scene's scope), `judge_prompt.md`, `gt/queries.json`, `verifier/`, `task.json`. For reading. |

The video is not in git (`IMG_1568.MOV`, 33 MB, iPhone, 30 s). To run the example, get it from the collector, put it
at `collected-scene/demo-yuzhou-s01/input/IMG_1568.MOV`, and make the task yourself:

```
cd sandbox
python -m r2s prepare ../examples/collected-scene/demo-yuzhou-s01        # -> tasks/demo-yuzhou-s01-any/
python -m r2s run --task tasks/demo-yuzhou-s01-any --agent codex --model gpt-6.3-astra --effort high
python -m r2s judge jobs/adhoc/<trial folder> --agent codex --model gpt-6-luna --effort medium
```

One measurement as the collector recorded it (`scene.json`):

```json
{
  "query_id": "demo-yuzhou-s01-q1",
  "point_a": "tip of the metal hook of the pink tape measure",
  "point_b": "front-right top corner of the white battery pack",
  "definition": "straight-line distance from A to B",
  "gt_value": 41.2, "gt_unit": "cm"
}
```

The same measurement as `prepare` wrote it for the judge (`gt/queries.json`). The judge gets only `what_to_measure`;
the scorer compares its answer with `expected`:

```json
{
 "id": "demo-yuzhou-s01-q1",
 "group": "rigid_distance",
 "what_to_measure": "Straight-line distance from A to B. A is the tip of the metal hook of the pink tape measure. B is the front-right top corner of the white battery pack. Give the value in cm.",
 "expected": 41.2,
 "unit": "cm",
 "error_bound": "10%"
}
```

To check a new machine in a few minutes without a video, run the small test task `sandbox/tests/tasks/smoke-table`
([sandbox quick start](../sandbox/README.md#quick-start)).
