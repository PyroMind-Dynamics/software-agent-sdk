import pytest

from pyromind_runtime.application.plan_execution import (
    delivery_rows,
    plan_delivery_source,
    plan_executions,
    with_platform_states,
)
from pyromind_runtime.application.sdk_execution_metadata import verified_plan_retries
from pyromind_runtime.domain.preparation import ProjectView
from pyromind_runtime.domain.snapshot import ConversationSnapshot, ExternalTaskState
from pyromind_runtime.domain.task_correlation import (
    ProjectTaskReference,
    TaskCorrelation,
)
from pyromind_runtime.domain.workflow_execution import WorkflowExecutionRequest
from pyromind_runtime.infrastructure.file_product_store import FileProductStore


def sft_graph(output_root, train_file):
    specs = {
        "reader": ("DatasetConfigBuilderMessageNode", {"messages_field": "messages"}),
        "dataset": ("DatasetConfigBuilderNode", {"train_data_path": train_file}),
        "base": ("ModelConfigBuilderNode", {"model_path": "/workspace/base"}),
        "sft": ("ModelTrainSFTNode", {"output_path": output_root + "/adapter"}),
        "merge": (
            "ModelMergeLoraNode",
            {"model_path": "/workspace/base", "output_path": output_root + "/merged"},
        ),
    }
    links = [
        ("reader", "dataset_kind_config", "dataset", "dataset_kind_config"),
        ("dataset", "dataset_config", "sft", "dataset_config"),
        ("base", "model_config", "sft", "model_config"),
        ("sft", "model_output_path", "merge", "lora_path"),
    ]
    return {
        "nodes": [
            {"id": key, "data": {"nodeType": kind, "config": config}}
            for key, (kind, config) in specs.items()
        ],
        "edges": [
            {"source": src, "sourceHandle": port, "target": dst, "targetHandle": slot}
            for src, port, dst, slot in links
        ],
    }


@pytest.mark.parametrize(
    "case",
    [
        "retry",
        "parallel",
        "other_attempt",
        "different_input",
        "unrelated_workflow",
        "disconnected_merge",
        "overlapping_outputs",
        "two_successes",
        "unverified_graph",
    ],
)
def test_same_attempt_train_retry_requires_verified_linked_sft_receipts(tmp_path, case):
    task = {"id": "train_run", "stage_id": "train", "name": "SFT", "kind": "train"}
    project = ProjectView.model_validate(
        {
            "project_id": "p",
            "conversation_id": "c",
            "plan_sequence": 4,
            "creation_command_id": "create",
            "cluster": "cn-east-1",
            "plan": {
                "stages": [{"id": "train", "name": "Train", "kind": "train"}],
                "tasks": [task],
            },
        }
    )
    (run,) = plan_executions(project, [{**task, "business_status": "failed"}])
    run = run.model_copy(
        update={"platform_task_id": "1456", "platform_task_ids": ("1456", "1457")}
    )
    snapshot = ConversationSnapshot.model_validate(
        {
            "conversation_id": "c",
            "capabilities": {},
            "project": project,
            "experiment_executions": [run],
        }
    )
    store = FileProductStore(tmp_path)
    store.create(snapshot, user_id="owner")
    external = []
    for i, task_id in enumerate(run.platform_task_ids):
        origin = "callback:1456:failed:turn" if i and case != "parallel" else None
        attempt = ProjectTaskReference(
            project_id="p",
            plan_sequence=4,
            task_id=task["id"],
            attempt=2 if i and case == "other_attempt" else 1,
        )
        corr = store.issue_task_correlation(
            TaskCorrelation(
                conversation_id="c",
                task_kind="workflow_run",
                cluster=project.cluster,
                origin_run_id=origin,
                execution=attempt,
            )
        )
        external.append(
            ExternalTaskState(
                task_id=task_id,
                kind="workflow_run",
                correlation=corr,
                status="succeeded" if i or case == "two_successes" else "failed",
                submitted_at=f"2026-11-30T10:0{i * 2}:00Z",
                updated_at=f"2026-11-30T10:0{i * 2 + 1}:00Z",
            )
        )
        workflow = sft_graph(
            "/workspace/" + ("1456" if case == "overlapping_outputs" else task_id),
            "/workspace/shard2"
            if i and case == "different_input"
            else "/workspace/rows",
        )
        if i and case == "disconnected_merge":
            workflow["edges"].pop()
        if i and case == "unrelated_workflow":
            workflow["nodes"] = []
        receipt = WorkflowExecutionRequest.model_validate(
            {
                "request_id": "sdk:" + task_id,
                "task_id": task_id,
                "correlation": corr,
                "conversation_id": "c",
                "status": "submitted",
                "workflow": workflow,
                "workflow_path": "version://" + task_id,
                "fingerprint": "hash",
                "summary": {}
                if i and case == "unverified_graph"
                else {"metadata_source": "studio_task"},
            }
        )
        store.save_workflow_execution_request(receipt, expected_revision=None)
    snapshot = snapshot.model_copy(update={"external_tasks": tuple(external)})
    retries = verified_plan_retries(store, snapshot, project)
    if case != "retry":
        assert not retries
        return
    winner = retries[run.run_id]
    assert winner.adapter_model_path == "/workspace/1457/adapter"
    assert winner.merged_model_path == "/workspace/1457/merged"
    assert set(winner.failed_output_dirs) == {"/1456/adapter", "/1456/merged"}
    delivery = plan_delivery_source(run, None, dataset_retry=winner)
    assert delivery.platform_task_ids == ("1457",)
    pending = {
        "id": task["id"],
        "stage_id": task["stage_id"],
        "attempt": 2,
        "business_status": "pending",
    }
    assert delivery_rows(project, [pending], (run,)) == [pending]
    effective = delivery_rows(project, [pending], (run,), verified_retries=retries)
    (recovering,) = plan_executions(project, effective, registered=(run,))
    assert recovering.run_id == run.run_id
    assert effective[0]["platform_task_id"] == winner.selected
    assert effective[0]["business_status"] == "in_progress"
    projected = with_platform_states(snapshot, dataset_retries=retries)
    assert projected.experiment_executions
    (current,) = projected.experiment_executions
    assert (current.platform_task_id, current.state) == ("1457", "waiting_analysis")
    assert current.platform_task_ids == ("1456", "1457")
    waiting = current.model_copy(update={"state": "waiting_platform"})
    restored = with_platform_states(
        snapshot.model_copy(update={"experiment_executions": (waiting,)}),
        dataset_retries=retries,
    )
    assert restored.experiment_executions == (current,)
