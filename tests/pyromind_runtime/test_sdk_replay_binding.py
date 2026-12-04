from copy import deepcopy

import pytest

from pyromind_common.platform.workflow_replay import prepare_replay_binding
from pyromind_runtime.application.sdk_execution_metadata import (
    bind_sdk_execution_metadata,
)

from .test_sdk_execution_metadata import _owned_task
from .test_version_integration import version_runtime as version_runtime


@pytest.fixture
async def archived_replay(version_runtime):
    runtime, submission, context = version_runtime
    await _owned_task(runtime, context, "workflow_run")
    metadata = {
        "task_id": "123",
        "workflow": {
            "name": "custom evaluation",
            "nodes": [
                {
                    "id": "worker",
                    "data": {
                        "nodeType": "CustomCommandCPUNode",
                        "config": {
                            "command": "python3 -u /workspace/custom.py "
                            "/workspace/model /workspace/val.jsonl /workspace/result",
                            "output_path": "/workspace/result",
                        },
                    },
                }
            ],
            "edges": [],
        },
    }
    store = runtime._store("c")
    receipt, _ = bind_sdk_execution_metadata(
        store, runtime.versions, metadata, context, platform_archive=True
    )
    binding = prepare_replay_binding(
        receipt.workflow,
        original_inputs={
            "candidate_model": "/workspace/model",
            "validation_dataset": "/workspace/val.jsonl",
            "output_uri": "/workspace/result",
        },
        command_template="python3 -u /workspace/custom.py "
        "{candidate_model} {validation_dataset} {output_uri}",
        command_binding_path="nodes[0].data.config.command",
        output_uri="/workspace/results/{graph_run_id}/{stage_run_id}",
        output_node_id="worker",
        assets={"/workspace/custom.py": "a" * 64},
    )
    return runtime, submission, context, store, metadata, receipt, binding


async def test_replay_annotation_preserves_execution_identity_and_archive(
    archived_replay,
):
    runtime, submission, context, store, metadata, before, binding = archived_replay
    project = runtime.versions.project("c", context)
    assert project is not None
    versions = runtime.versions.store.list_versions(project.id)
    annotation = {**metadata, "replay_binding": binding.model_dump(mode="json")}
    after, _ = bind_sdk_execution_metadata(store, runtime.versions, annotation, context)
    assert after.revision == before.revision + 1
    assert after.replay_binding == binding
    assert after.model_dump(
        exclude={"replay_binding", "revision"}
    ) == before.model_dump(exclude={"replay_binding", "revision"})
    assert runtime.versions.store.list_versions(project.id) == versions
    for arguments, archive in (
        (annotation, False),
        (metadata, True),
        (metadata, False),
    ):
        current, _ = bind_sdk_execution_metadata(
            store, runtime.versions, arguments, context, platform_archive=archive
        )
        assert current == after
    assert submission.submissions == []


async def test_replay_annotation_can_be_corrected_without_rewriting_execution(
    archived_replay,
):
    runtime, _, context, store, metadata, _, binding = archived_replay
    first, _ = bind_sdk_execution_metadata(
        store,
        runtime.versions,
        {**metadata, "replay_binding": binding.model_dump(mode="json")},
        context,
    )
    corrected = binding.model_copy(
        update={"output_uri": "/workspace/corrected/{graph_run_id}"}
    )
    annotation = {**metadata, "replay_binding": corrected.model_dump(mode="json")}
    after, _ = bind_sdk_execution_metadata(store, runtime.versions, annotation, context)
    assert after.replay_binding == corrected
    assert after.revision == first.revision + 1
    assert after.model_dump(exclude={"replay_binding", "revision"}) == first.model_dump(
        exclude={"replay_binding", "revision"}
    )
    repeated, _ = bind_sdk_execution_metadata(
        store, runtime.versions, annotation, context
    )
    assert repeated == after


@pytest.mark.parametrize("change", ["graph", "restoration", "asset", "credential"])
async def test_replay_annotation_rejects_mutation_and_unsafe_metadata(
    archived_replay, change
):
    runtime, _, context, store, metadata, _, binding = archived_replay
    annotation = {
        **deepcopy(metadata),
        "replay_binding": binding.model_dump(mode="json"),
    }
    if change == "graph":
        annotation["workflow"]["nodes"][0]["data"]["config"]["command"] += " --changed"
    elif change == "restoration":
        bind_sdk_execution_metadata(store, runtime.versions, annotation, context)
        annotation["replay_binding"]["original_inputs"]["candidate_model"] = (
            "/workspace/wrong"
        )
    elif change == "asset":
        annotation["replay_binding"]["assets"] = {"relative.py": "a" * 64}
    else:
        annotation["replay_binding"]["command_template"] += (
            "; export DF_API_KEY=must-not-persist"
        )
    with pytest.raises(ValueError):
        bind_sdk_execution_metadata(store, runtime.versions, annotation, context)
