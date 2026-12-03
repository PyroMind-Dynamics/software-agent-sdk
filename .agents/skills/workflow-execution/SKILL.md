---
name: workflow-execution
description: Formally run an existing Pyromind Storage workflow and follow its task result when requested.
---

# Workflow execution

Use `public_data/workflow_canvas/workflow.py` for the generated canvas, or the
actual `/workspace/.../workflow.py` Storage path.

1. Call `validate_workflow_dsl` and read the graph from its visible
   `validated_workflow_path`. Stop if the path is missing or `artifact_unavailable`
   is returned, even when `valid=true`.
2. In the current terminal, call
   `pyromind_common.platform.workflows.submit_workflow(client, workflow, out_id=...)`
   with `PyroMindAPIClient(max_retries=0)` and the current task's supplied out_id.
   Complete plan/configuration edits before submission. Print the returned task ID
   and status in that submission call, report them, and end the turn without
   another tool call. Update the ledger after the terminal callback.
   Reconcile an uncertain create result before another submission.

For flat Vision training, verify images in the final bound train/validation
manifests using the training mount before submission.

## Submit the validated workflow

Before submission, follow [submission context and waiting](references/submission-context.md).
For a Project task, match the approved project/task/attempt and use its
`out_ids["workflow_run"]`; blocked, waiting or missing contexts must not fall back
to an ordinary context. Use the Project selection example in that reference.

Use the returned `validated_workflow_path`. The example below is only for an
ordinary, non-Project workflow.

```python
import json
import os
from pathlib import Path

from pyromind_sdk import PyroMindAPIClient
from pyromind_common.platform.workflows import submit_workflow

workflow = json.loads(Path(validated_workflow_path).read_text())
out_id = json.loads(os.environ["PYROMIND_TASK_CONTEXTS"])["workflow_run"]
with PyroMindAPIClient(max_retries=0) as client:
    task = submit_workflow(client, workflow, out_id=out_id)
print(json.dumps({"task_id": task.task_id, "status": task.status}))
```

## Follow the callback

On the terminal callback, use the submitted task ID:

- Failed: call `pyromind_common.platform.inspection.inspect_workflow_task(client,
  task_id)`, then query the failed node with `node_id` and `include_log=True`.
  Missing node states remain unknown. Compare logs with the submitted DSL and
  bound data; fix verified issues within the authorized scope, validate, and
  submit the revised workflow.
- Succeeded: verify the requested outputs. For authorized training follow-up,
  use [training-analysis](../training-analysis/SKILL.md) for artifacts and metrics,
  or [inference-evaluation](../inference-evaluation/SKILL.md) with the verified
  model and specified dataset. Select checkpoints only when requested, using
  matching saved validation predictions. Identify the run analyzed when there
  are several training stages.
- Stopped or terminated: report the task status.
