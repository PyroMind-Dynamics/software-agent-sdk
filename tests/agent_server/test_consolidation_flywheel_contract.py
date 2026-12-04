from __future__ import annotations

import json
import shlex
import subprocess
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from PIL import Image

from pyromind_agent_server.echomind_dataset_runtime import (
    DatasetRuntimeExecutor,
    PlatformDatasetRuntimeExecutor,
)
from pyromind_agent_server.echomind_evaluator_runtime import EvaluatorRuntimeExecutor
from pyromind_agent_server.echomind_lineage_storage import ArchiveOutbox
from pyromind_agent_server.echomind_lineage_submission import (
    attempt_prefix,
    record_prepared_workflow,
)
from pyromind_agent_server.echomind_projects import (
    ProjectNodeInputBinding,
    ProjectStore,
)
from pyromind_agent_server.echomind_publication import PublicationStore, PublishedGraph
from pyromind_agent_server.echomind_run_lineage import get_lineage_run
from pyromind_agent_server.echomind_runtime_scheduler import RuntimeGraphScheduler
from pyromind_agent_server.echomind_train_runtime import (
    TrainRuntimeExecutor,
    TrainTaskState,
    TrainWorkflowBackend,
    prepare_workflow_for_submission,
)

from .test_echomind_runtime_scheduler import (
    _published_project,
    _SchedulerEvaluatorBackend,
    _SchedulerTrainBackend,
)


_PREPARE = """
import json, sys
from pathlib import Path
source, output, domain = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
if source.is_dir():
    rows = [json.loads(p.read_text()) for p in sorted(source.glob('*.json'))]
else:
    rows = [json.loads(line) for line in source.read_text().splitlines()]
selected = rows[::2] if domain == 'vision' else [
    {**row, 'id': row['id'] + '-' + str(copy)} for row in rows for copy in range(2)]
output.mkdir(parents=True, exist_ok=True)
(output / 'train_messages.jsonl').write_text(
    ''.join(json.dumps(row) + '\\n' for row in selected))
"""
_SCORE = """
import json, sys
from pathlib import Path
model, data, report = (Path(p) for p in sys.argv[1:])
assert (model / 'config.json').is_file()
assert len(data.read_text().splitlines()) == 2
report.parent.mkdir(parents=True, exist_ok=True)
report.write_text(json.dumps({'accuracy': 0.1, 'samples': 2}))
"""


def _jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def _node(identity: str, kind: str, **config) -> dict:
    return {"id": identity, "data": {"nodeType": kind, "config": config}}


@pytest.fixture(
    params=[("vision", 3), ("text", 10)], ids=["vision-filter", "text-expand"]
)
def flywheel_contract(request, tmp_path, monkeypatch):
    domain, expected_rows = request.param
    root, mount = tmp_path / "projects", tmp_path / "storage"
    project, original = _published_project(
        root,
        dataset_runtime=True,
        train_runtime=True,
        evaluator_runtime=True,
        development=True,
    )

    def local(uri: str) -> Path:
        assert uri.startswith("/workspace/")
        return mount / uri.removeprefix("/workspace/")

    private = "/workspace/.pyromind-agent/conversation-1"
    output_root = f"{private}/echomind-runs/{{graph_run_id}}/{{stage_run_id}}"
    source = f"/workspace/datasets/{domain}/source"
    rows = []
    for index in range(5):
        if domain == "vision":
            image = f"{source}/image-{index}.png"
            local(image).parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (4, 4), (index, index, index)).save(local(image))
            row = {
                "id": str(index),
                "images": [image],
                "prompt": "Inspect",
                "answer": "PASS",
            }
            path = local(f"{source}/{index}.json")
            path.write_text(json.dumps(row))
        else:
            row = {
                "id": str(index),
                "dialogue": [
                    {"role": "user", "content": f"Question {index}"},
                    {"role": "assistant", "content": "intent-a"},
                ],
            }
        rows.append(row)
    if domain == "text":
        source += ".jsonl"
        _jsonl(local(source), rows)
    train_val, eval_data = (
        f"/workspace/datasets/{domain}/{name}.jsonl"
        for name in ("train-validation", "evaluation")
    )
    heldout = {**rows[0], "id": "heldout"}
    if domain == "vision":
        image = f"/workspace/datasets/{domain}/heldout.png"
        Image.new("RGB", (4, 4), (250, 250, 250)).save(local(image))
        heldout["images"] = [image]
    _jsonl(local(train_val), [heldout])
    _jsonl(local(eval_data), [{"id": f"eval-{index}"} for index in range(2)])
    scripts = {}
    for name, content in (("prepare", _PREPARE), ("score", _SCORE)):
        uri = f"{private}/public_data/{domain}/{name}.py"
        local(uri).parent.mkdir(parents=True, exist_ok=True)
        local(uri).write_text(content)
        scripts[name] = uri
    assets = {
        uri: sha256(local(uri).read_bytes()).hexdigest() for uri in scripts.values()
    }

    nodes = deepcopy(project.graph.nodes)
    dataset, train, evaluator = nodes
    dataset.outputs["val_messages"] = dataset.outputs["val_messages"].model_copy(
        update={"required": False}
    )
    dataset_config = {
        "dataset_runtime": {
            "workflow": {
                "nodes": [_node("prepare", "CustomCommandCPUNode", command="", cpu=2)],
                "edges": [],
            },
            "command_binding_path": "nodes[0].data.config.command",
            "command_template": (
                f"python3 {shlex.quote(scripts['prepare'])} "
                f"{{source_batch}} {{output_uri}} {domain}"
            ),
            "output_uri": f"{output_root}/dataset",
        }
    }
    for node, value in ((train, train_val), (evaluator, eval_data)):
        node.inputs["validation_dataset"] = node.inputs[
            "validation_dataset"
        ].model_copy(
            update={"binding": ProjectNodeInputBinding(kind="literal", value=value)}
        )
    reader = (
        {
            "nodeType": "DatasetConfigBuilderVisionNode",
            "config": {
                "image_field": "images",
                "user_prompt_field": "prompt",
                "assistant_response_field": "answer",
            },
        }
        if domain == "vision"
        else {
            "nodeType": "DatasetConfigBuilderMessageNode",
            "config": {"messages_field": "dialogue"},
        }
    )
    train_config = {
        "train_runtime": {
            "workflow": {
                "nodes": [
                    {"id": "reader", "data": reader},
                    {
                        "id": "data",
                        "data": {
                            "nodeType": "DatasetConfigBuilderNode",
                            "config": {
                                "train_data_path": "",
                                "val_data_path": train_val,
                            },
                        },
                    },
                    {
                        "id": "trainer",
                        "data": {
                            "nodeType": "ModelTrainSFTNode",
                            "config": {
                                "model_path": "/workspace/models/base",
                                "epochs": 2,
                                "output_path": "",
                            },
                        },
                    },
                ],
                "edges": [
                    {
                        "source": "reader",
                        "sourceHandle": "dataset_kind_config",
                        "target": "data",
                        "targetHandle": "dataset_kind_config",
                    },
                    {
                        "source": "data",
                        "sourceHandle": "dataset_config",
                        "target": "trainer",
                        "targetHandle": "dataset_config",
                    },
                ],
            },
            "workflow_bindings": {
                "nodes[1].data.config.train_data_path": "train_dataset"
            },
            "output_node_id": "trainer",
            "output_uri": f"{output_root}/model",
        }
    }
    eval_config = {
        "evaluator_runtime": {
            "workflow": {
                "nodes": [_node("score", "CustomCommandCPUNode", command="", cpu=2)],
                "edges": [],
            },
            "command_binding_path": "nodes[0].data.config.command",
            "command_template": (
                f"python3 {shlex.quote(scripts['score'])} "
                f"{{candidate_model}} {eval_data} {{output_uri}}"
            ),
            "output_uri": f"{output_root}/eval/report.json",
        }
    }
    nodes = [
        node.model_copy(update={"config": config})
        for node, config in zip(
            nodes, (dataset_config, train_config, eval_config), strict=True
        )
    ]
    project = project.model_copy(
        update={"graph": project.graph.model_copy(update={"nodes": nodes})}
    )
    ProjectStore(root).save(project)
    publication = PublishedGraph.build(
        release_id=str(uuid4()),
        project_id=project.project.project_id,
        source_graph_id=original.source_graph_id,
        source_graph_digest=original.source_graph_digest,
        runtime_requirements=original.runtime_requirements,
        promotion_policy=original.promotion_policy,
        nodes=nodes,
        edges=original.edges,
        published_by="42",
    )
    PublicationStore(root).save(publication)
    workflow_before = deepcopy({node.id: node.config for node in nodes})
    submitted = {}

    def capture(stage, spec):
        workflow = prepare_workflow_for_submission(spec.workflow, spec=spec)
        submitted[stage] = (spec, workflow)
        record_prepared_workflow(workflow, task_name=spec.task_name, context=None)
        return workflow

    def execute(workflow):
        command = workflow["nodes"][0]["data"]["config"]["command"]
        subprocess.run(
            ["sh", "-c", command.replace("/workspace/", str(mount) + "/")],
            check=True,
            capture_output=True,
            text=True,
        )

    dataset_backend = Mock(spec=TrainWorkflowBackend)
    dataset_backend.find_task_by_name.return_value = None

    def submit_dataset(*, spec, request_context):
        execute(capture("dataset", spec))
        return "dataset-task-1"

    dataset_backend.submit_workflow.side_effect = submit_dataset
    dataset_backend.query_task.side_effect = lambda **kw: TrainTaskState(
        status="succeeded",
        message="Dataset completed",
        output_uri=kw["spec"].output_uri,
        observed_output_files=("train_messages.jsonl",),
    )
    train_backend, eval_backend = _SchedulerTrainBackend(), _SchedulerEvaluatorBackend()
    for stage, backend in (("train", train_backend), ("eval", eval_backend)):
        submit, query = backend.submit_workflow, backend.query_task

        def submit_bound(*, spec, request_context, stage=stage, submit=submit):
            workflow = capture(stage, spec)
            if stage == "train":
                data = workflow["nodes"][1]["data"]["config"]
                samples = [
                    json.loads(line)
                    for line in local(data["train_data_path"]).read_text().splitlines()
                ]
                assert len(samples) == expected_rows
                if domain == "vision":
                    assert all(
                        sample["prompt"] and sample["answer"] and sample["images"]
                        for sample in samples
                    )
                else:
                    assert all(
                        sample["dialogue"][-1]["role"] == "assistant"
                        for sample in samples
                    )
                assert data["val_data_path"] == train_val
                output = local(spec.output_uri)
                output.mkdir(parents=True)
                (output / "config.json").write_text('{"model_type":"fixture"}')
            else:
                execute(workflow)
            return submit(spec=spec, request_context=request_context)

        def query_bound(*, spec, query=query, **kw):
            return query(spec=spec, **kw).model_copy(
                update={"output_uri": spec.output_uri}
            )

        monkeypatch.setattr(backend, "submit_workflow", submit_bound)
        monkeypatch.setattr(backend, "query_task", query_bound)
    scheduler = RuntimeGraphScheduler(
        projects_root=root,
        executors={
            "dataset_runtime": DatasetRuntimeExecutor(
                workflow_executor=PlatformDatasetRuntimeExecutor(
                    projects_root=root,
                    backend=dataset_backend,
                )
            ),
            "train_runtime": TrainRuntimeExecutor(
                projects_root=str(root), backend=train_backend
            ),
            "evaluator_runtime": EvaluatorRuntimeExecutor(
                projects_root=str(root), backend=eval_backend
            ),
        },
    )
    return SimpleNamespace(
        root=root,
        project=project,
        publication=publication,
        scheduler=scheduler,
        source=source,
        expected_rows=expected_rows,
        assets=assets,
        local=local,
        train_val=train_val,
        eval_data=eval_data,
        submitted=submitted,
        dataset_backend=dataset_backend,
        train_backend=train_backend,
        eval_backend=eval_backend,
        workflow_before=workflow_before,
    )


def test_domain_workflows_keep_fixed_inputs_and_advance_with_real_outputs(
    flywheel_contract,
):
    case = flywheel_contract
    run = case.scheduler.start(
        project=case.project,
        published=case.publication,
        request_id="domain-round",
        inputs={"data": case.source, "base_model": "/workspace/models/base"},
        execution_mode="debug",
    )
    assert run.status == "waiting_external"
    assert case.train_backend.submit_count == case.eval_backend.submit_count == 0
    for task, submissions in (
        ("dataset-task-1", (1, 0)),
        ("dataset-task-1", (1, 0)),
        ("train-task-1", (1, 1)),
        ("train-task-1", (1, 1)),
        ("evaluator-task-1", (1, 1)),
        ("evaluator-task-1", (1, 1)),
    ):
        run = case.scheduler.callback_by_provider_task(
            provider_run_id=task, status="Succeeded"
        )
        assert run is not None, task
        assert (
            case.train_backend.submit_count,
            case.eval_backend.submit_count,
        ) == submissions
    assert run.status == "succeeded"
    assert case.dataset_backend.submit_workflow.call_count == 1
    assert case.train_backend.submit_count == case.eval_backend.submit_count == 1
    stages = case.scheduler.stage_run_store.list_for_graph_run(
        project_id=case.project.project.project_id,
        graph_run_id=run.run_id,
    )
    assert [stage.node_id for stage in stages] == ["dataset", "train", "evaluator"]
    assert all(stage.status == "succeeded" for stage in stages)
    dataset, train, evaluation = stages
    assert [ref.metadata["port"] for ref in dataset.output_refs] == ["train_messages"]
    output = case.submitted["dataset"][0].output_uri
    assert (
        len(case.local(output + "/train_messages.jsonl").read_text().splitlines())
        == case.expected_rows
    )
    assert not case.local(output + "/val_messages.jsonl").exists()
    assert (
        json.loads(case.local(case.submitted["eval"][0].output_uri).read_text())[
            "accuracy"
        ]
        == 0.1
    )
    assert case.workflow_before == {
        node.id: node.config for node in case.project.graph.nodes
    }
    assert case.assets == {
        uri: sha256(case.local(uri).read_bytes()).hexdigest() for uri in case.assets
    }
    train_before = deepcopy(case.workflow_before["train"]["train_runtime"]["workflow"])
    train_before["nodes"][1]["data"]["config"]["train_data_path"] = (
        output + "/train_messages.jsonl"
    )
    train_before["nodes"][2]["data"]["config"]["output_path"] = case.submitted["train"][
        0
    ].output_uri
    assert case.submitted["train"][1] == train_before
    lineage = get_lineage_run(case.root, run.project_id, run.run_id)
    attempts = {node["node_id"]: node["attempts"][0] for node in lineage["nodes"]}
    training = {
        binding["port"]: binding for binding in attempts["train"]["input_bindings"]
    }
    assert training["train_dataset"]["producer_stage_run_id"] == dataset.run_id
    assert training["validation_dataset"]["kind"] == "literal"
    assert training["validation_dataset"]["uri"] == case.train_val
    evaluated = {
        binding["port"]: binding for binding in attempts["evaluator"]["input_bindings"]
    }
    assert evaluated["candidate_model"]["producer_stage_run_id"] == train.run_id
    assert evaluated["validation_dataset"]["uri"] == case.eval_data
    box = ArchiveOutbox(case.root, run.project_id)
    assert box.entry(f"runs/{run.run_id}/manifest.json")
    for stage in (dataset, train, evaluation):
        prefix = attempt_prefix(run, stage)
        assert box.entry(
            f"{prefix}/tasks/{stage.task_runs[0].task_run_id}/prepared.json"
        )
