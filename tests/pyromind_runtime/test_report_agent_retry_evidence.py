import json
from unittest.mock import Mock

from pyromind_runtime.application.report_agent import prepare_report_outputs
from pyromind_runtime.domain.capabilities import HarnessCapabilities
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.experiment_execution import ExperimentExecutionView
from pyromind_runtime.domain.experiment_plans import ExperimentTask
from pyromind_runtime.ports.harness import ProjectReportAgent, SessionHandle
from pyromind_runtime.ports.storage import EvaluationStorage


async def test_report_tools_only_read_and_deliver_evidence_from_the_successful_retry():
    old = "/workspace/runs/first"
    winner = "/workspace/runs/first-retry"
    train = f"{winner}/train.jsonl"
    failed = f"{old}/train.jsonl"
    storage = Mock(spec=EvaluationStorage)
    storage.list.side_effect = lambda p: (
        {"first", "first-retry"} if p == "/runs" else {"train.jsonl"}
    )
    storage.read.return_value = b'{"label":"pass"}'
    task = ExperimentTask.model_validate(
        {
            "id": "prepare",
            "stage_id": "s",
            "name": "Prepare dataset",
            "outputs": [
                {"kind": "dataset", "name": "data"},
                {"kind": "report", "name": "report"},
            ],
        }
    )
    run = ExperimentExecutionView(
        project_id="p",
        plan_sequence=1,
        stage_id="s",
        stage_snapshot={"kind": "dataset"},
        run_id="run",
        task_id=task.id,
        task_name=task.name,
        role_id="main",
        state="succeeded",
        report_state="registering",
        platform_task_id="2",
        platform_task_ids=("2",),
    )

    async def prepare(handle, role, evidence, context, tool):
        assert evidence["evidence_paths"] == ["/workspace/runs", train]
        assert evidence["known_outputs"] == {}
        assert evidence["output_directories"] == [winner]
        assert evidence["platform_task_ids"] == ["2"]
        assert (await tool("list_evidence", {"path": "/runs"}))["names"] == [
            "first-retry"
        ]
        rejected = {"error": "invalid_output", "field": "superseded_platform_output"}
        assert await tool("list_evidence", {"path": old}) == rejected
        assert await tool("read_evidence", {"path": failed}) == rejected
        storage.read.assert_not_called()
        assert "text" in await tool("read_evidence", {"path": train})
        body = {
            "schema_version": 1,
            "metrics": [{"label": "samples", "value": 1}],
            "files": [
                {
                    "name": "data",
                    "path": train,
                    "sample_count": 1,
                    "distributions": {"label": {"pass": 1}},
                }
            ],
        }
        args = {"outputs": {"data": failed}, "report": body}
        assert await tool("submit_report", args) == rejected
        args["outputs"] = {"data": train}
        body["files"][0]["path"] = failed
        assert await tool("submit_report", args) == rejected
        body["files"][0]["path"] = train
        body["evidence_paths"] = [failed]
        assert await tool("submit_report", args) == rejected
        storage.write.assert_not_called()
        body["evidence_paths"] = [train]
        assert await tool("submit_report", args) == {"accepted": True}

    outputs = await prepare_report_outputs(
        Mock(spec=ProjectReportAgent, prepare_project_report=prepare),
        SessionHandle(
            session_id="s", adapter_session_ref="s", capabilities=HarnessCapabilities()
        ),
        RequestContext(user_id="owner"),
        storage,
        task,
        run,
        {
            "verified_outputs": {"data": failed},
            "evidence_paths": ["/runs", failed, train],
        },
        (old, winner),
        lambda _: None,
        failed_output_dirs=("/runs/first",),
    )
    assert outputs["data"] == train
    assert json.loads(storage.write.call_args.args[1])["source"] == {
        "platform_task_id": "2"
    }
