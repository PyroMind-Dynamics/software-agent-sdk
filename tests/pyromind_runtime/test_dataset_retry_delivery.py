import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from pyromind_runtime.application.conversation_runtime import ConversationRuntime
from pyromind_runtime.application.plan_artifact_delivery import (
    InvalidPlanDelivery,
    delivery_key,
    validate_plan_report,
)
from pyromind_runtime.application.plan_execution import (
    plan_delivery_source,
    plan_executions,
    platform_results_ready,
    with_platform_states,
)
from pyromind_runtime.application.sdk_execution_metadata import verified_dataset_retries
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.events import ProductEvent
from pyromind_runtime.domain.preparation import PreparationPolicy, ProjectView
from pyromind_runtime.domain.snapshot import ConversationSnapshot, ExternalTaskState
from pyromind_runtime.domain.task_correlation import (
    ProjectTaskReference,
    TaskCorrelation,
)
from pyromind_runtime.domain.workflow_execution import WorkflowExecutionRequest
from pyromind_runtime.infrastructure.file_product_store import FileProductStore


@pytest.fixture
def dataset_attempt(tmp_path):
    project = ProjectView.model_validate(
        {
            "project_id": "project",
            "conversation_id": "chat",
            "cluster": "cn-east-1",
            "plan_sequence": 5,
            "creation_command_id": "create",
            "plan": {
                "stages": [{"id": "prepare", "name": "Prepare", "kind": "dataset"}],
                "tasks": [
                    {
                        "id": "prelabel",
                        "stage_id": "prepare",
                        "kind": "data",
                        "name": "Prelabel",
                        "outputs": [
                            {"name": "data", "kind": "dataset"},
                            {"name": "report", "kind": "report"},
                        ],
                    }
                ],
            },
        }
    )
    (run,) = plan_executions(
        project,
        [
            {
                "id": "prelabel",
                "stage_id": "prepare",
                "business_status": "completed",
                "attempt": 1,
            }
        ],
    )
    run = run.model_copy(
        update={"platform_task_id": "1446", "platform_task_ids": ("1446", "1447")}
    )
    snapshot = ConversationSnapshot.model_validate(
        {
            "conversation_id": "chat",
            "capabilities": {},
            "project": project,
            "experiment_executions": [run],
        }
    )
    store = FileProductStore(tmp_path)
    store.create(snapshot, user_id="owner")
    ref = ProjectTaskReference(
        project_id="project", task_id="prelabel", plan_sequence=5, attempt=1
    )
    corr = store.issue_task_correlation(
        TaskCorrelation(
            conversation_id="chat",
            task_kind="data_preparation",
            cluster="cn-east-1",
            execution=ref,
        )
    )
    tasks = []
    for i, identity in enumerate(run.platform_task_ids):
        task = ExternalTaskState.model_validate(
            {
                "task_id": identity,
                "kind": "data_preparation",
                "correlation": corr,
                "submitted_at": f"2026-11-30T10:0{i * 2}:00+08:00",
                "updated_at": f"2026-11-30T10:0{i * 2 + 1}:00+08:00",
                "status": "failed" if i == 0 else "succeeded",
            }
        )
        tasks.append(task)
        receipt = WorkflowExecutionRequest.model_validate(
            {
                "request_id": "sdk:" + identity,
                "task_id": identity,
                "correlation": corr,
                "conversation_id": "chat",
                "status": "submitted",
                "summary": {"metadata_source": "studio_task"},
                "workflow_path": "version://" + identity,
                "fingerprint": "abc",
                "workflow": {"nodes": [{"id": "1"}]},
                "dataset_recipe": {
                    "source_path": "/workspace/input.jsonl",
                    "output_directory": "/workspace/" + identity,
                    "command_template": "process",
                    "assets": [],
                    "uses_labeling_gateway": True,
                },
            }
        )
        store.save_workflow_execution_request(receipt, expected_revision=None)
    return (
        store,
        snapshot.model_copy(update={"external_tasks": tuple(tasks)}),
        project,
        run,
    )


def test_failed_dataset_receipt_is_history_and_only_retry_can_deliver(dataset_attempt):
    store, snapshot, project, run = dataset_attempt
    retries = verified_dataset_retries(store, snapshot, project)
    source = plan_delivery_source(run, None, dataset_retry=retries[run.run_id])
    assert source.platform_task_ids == ("1447",) and source.platform_task_id == "1447"
    assert platform_results_ready(source, {"1446": "failed", "1447": "succeeded"})
    projected = with_platform_states(snapshot, dataset_retries=retries)
    assert projected.experiment_executions
    (shown,) = projected.experiment_executions
    assert shown.platform_task_id == "1447"
    assert shown.platform_task_ids == ("1446", "1447")
    assert shown.state == "succeeded"

    report = {
        "schema_version": 1,
        "source": {"platform_task_id": "1447"},
        "metrics": [{"label": "rows", "value": 5}],
        "checks": {"verified": True},
        "files": [{"name": "data", "path": "/workspace/1447/train.jsonl", "rows": 5}],
    }
    storage = Mock()
    storage.list.return_value = {"train.jsonl", "report.json"}
    paths = {"data": "/1447/train.jsonl", "report": "/review/report.json"}

    def validate():
        storage.read.return_value = json.dumps(report).encode()
        return validate_plan_report(
            storage,
            project.plan.tasks[0],
            source,
            paths,
            require_schema_version=True,
            failed_output_dirs=retries[run.run_id].failed_output_dirs,
        )

    assert validate()["metrics"]
    report["source"] = {"platform_task_ids": ["1446", "1447"]}
    with pytest.raises(InvalidPlanDelivery) as wrong_source:
        validate()
    assert wrong_source.value.field == "source.platform_task_id"
    report["source"] = {"platform_task_id": "1447"}
    report["files"][0]["path"] = "/workspace/1446/train.jsonl"
    with pytest.raises(InvalidPlanDelivery) as failed_output:
        validate()
    assert failed_output.value.field == "superseded_platform_output"


@pytest.mark.parametrize(
    "variant",
    [
        "two_successes",
        "overlap",
        "wrong_task",
        "unsigned",
        "other_input",
        "missing_receipt",
    ],
)
def test_ambiguous_dataset_tasks_never_collapse(dataset_attempt, variant):
    store, snapshot, project, _ = dataset_attempt
    first, second = snapshot.external_tasks
    receipts = store.load_workflow_execution_requests()
    req = receipts["sdk:1447"]
    if variant == "two_successes":
        first = first.model_copy(update={"status": "succeeded"})
    elif variant == "overlap":
        second = second.model_copy(update={"submitted_at": first.submitted_at})
    elif variant == "missing_receipt":
        del receipts[req.request_id]
    elif variant == "other_input":
        assert req.dataset_recipe
        recipe = req.dataset_recipe.model_copy(
            update={"source_path": "/workspace/shard2.jsonl"}
        )
        receipts[req.request_id] = req.model_copy(update={"dataset_recipe": recipe})
    else:
        assert second.correlation and second.correlation.execution
        corr = second.correlation.model_copy(update={"signature": None})
        if variant == "wrong_task":
            corr = store.issue_task_correlation(
                corr.model_copy(
                    update={
                        "execution": second.correlation.execution.model_copy(
                            update={"task_id": "another"}
                        )
                    }
                )
            )
        second = second.model_copy(update={"correlation": corr})
        receipts[req.request_id] = req.model_copy(update={"correlation": corr})
    verified_store = Mock(wraps=store)
    verified_store.load_workflow_execution_requests.return_value = receipts
    current = snapshot.model_copy(update={"external_tasks": (first, second)})
    assert not verified_dataset_retries(verified_store, current, project)


@pytest.mark.parametrize("prior_state", ["succeeded", "failed"])
async def test_train_waits_for_current_dataset_outputs_while_report_is_running(
    dataset_attempt, monkeypatch, tmp_path, prior_state
):
    store, snapshot, project, run = dataset_attempt
    definition = project.model_dump(mode="json")
    definition["plan"]["stages"].append(
        {"id": "training", "kind": "train", "name": "Training"}
    )
    definition["plan"]["tasks"].append(
        {
            "id": "train",
            "name": "Train",
            "stage_id": "training",
            "kind": "train",
            "inputs": [
                {"name": "samples", "task_id": "prelabel", "output_name": "data"}
            ],
        }
    )
    project = ProjectView.model_validate(definition)
    failed = "/workspace/1446/train.jsonl"
    succeeded = "/workspace/1447/train.jsonl"
    previous = run.model_copy(
        update={
            "report_state": "registering",
            "report_evidence_key": "earlier-source",
            "state": prior_state,
            "execution_outputs": {"data": failed},
            "delivery_outputs": {"data": failed},
        }
    )
    for external in snapshot.external_tasks:
        store.append(
            ProductEvent(
                conversation_id="chat",
                type="external_task.submitted",
                payload={
                    **external.model_dump(mode="json"),
                    "output_dir": f"/workspace/{external.task_id}",
                },
            )
        )
    store.append(
        ProductEvent(
            conversation_id="chat",
            type="experiment_execution.changed",
            payload={"execution": previous.model_dump(mode="json")},
        )
    )
    policy = PreparationPolicy.model_validate(
        {"workflow_nodes": [{"id": "prepare", "name": "Dataset"}]}
    )
    monkeypatch.setattr(store, "preparation_policy", lambda: policy)
    adapter = Mock(
        harness_id="pi",
        prepare_project_report=AsyncMock(),
        read_workspace_text=AsyncMock(),
    )
    runtime = ConversationRuntime(
        tmp_path / "sessions",
        {"pi": adapter},
        versions=Mock(),
        observation_storage_factory=Mock(),
    )
    monkeypatch.setattr(runtime, "get_project", AsyncMock(return_value=project))
    monkeypatch.setattr(runtime, "_artifact_versions", lambda *_: [])
    monkeypatch.setattr(runtime, "_queue_stage_analyses", AsyncMock())
    queue = Mock()
    monkeypatch.setattr(runtime, "_queue_task", queue)
    active = Mock(
        adapter=adapter,
        context=RequestContext(user_id="owner", cookie="test-session"),
        plan_projection_lock=asyncio.Lock(),
        stopping=False,
    )
    active.handle.session_id = "chat"
    report_finished = asyncio.Event()

    async def wait_for_report():
        await report_finished.wait()

    worker = asyncio.create_task(wait_for_report())
    runtime._stage_analysis_workers[delivery_key(run, "report")] = worker
    try:
        for path in (failed, succeeded):
            row = {
                "id": "prelabel",
                "stage_id": "prepare",
                "business_status": "failed"
                if prior_state == "failed" and path == failed
                else "completed",
                "verified_outputs": {"data": path},
                "attempt": 1,
            }
            adapter.read_workspace_text.return_value = json.dumps({"tasks": [row]})
            rows = await runtime._capture_plan_progress(active, store)
            assert rows
            projected = runtime._plan_attempt(
                store.load_snapshot(), project, "prelabel"
            )
            assert projected and projected.platform_task_id == "1447"
            assert projected.report_state == "registering" and not worker.done()
            assert failed not in [
                *projected.execution_outputs.values(),
                *projected.delivery_outputs.values(),
            ]
            if path == failed:
                queue.assert_not_called()
            else:
                queue.assert_called_once()
                assert json.loads(queue.call_args.args[4].splitlines()[-1])[
                    "inputs"
                ] == {"samples": succeeded}
    finally:
        report_finished.set()
        await worker
