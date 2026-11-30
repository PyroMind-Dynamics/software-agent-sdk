from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest

from pyromind_agent_server import echomind_dataset_observations as observations
from pyromind_agent_server.echomind_graph_runs import ArtifactRef, GraphRunStore
from pyromind_agent_server.echomind_stage_executors import StageArtifactPayload
from pyromind_agent_server.echomind_stage_runs import ProjectRunStore
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.ports.storage import EvaluationStorageTooLargeError
from tests.agent_server.test_echomind_runtime_scheduler import _published_project


@pytest.fixture
def dataset_round(tmp_path):
    project, release = _published_project(tmp_path)
    pid = project.project.project_id
    run = GraphRunStore(tmp_path).create(
        project_id=pid,
        release_id=release.release_id,
        release_digest=release.content_sha256,
        trigger="manual",
        request_id="sample",
        inputs={"sample_count": 99},
        lineage_recording=True,
        lineage_cluster=project.project.cluster,
    )
    store = ProjectRunStore(tmp_path)
    stage = store.start(
        project=project,
        node=release.nodes[0],
        graph_run_id=run.run_id,
        mode="published_run",
    )
    artifacts, refs = [], []
    for port, output in release.nodes[0].outputs.items():
        path = f"/workspace/datasets/{port}.jsonl"
        metadata = (
            {
                "sample_count": 5,
                "stats": {
                    "files": [
                        {"path": path, "distributions": {"label": {"ok": 4, "ng": 1}}}
                    ]
                },
            }
            if port == "train_messages"
            else {}
        )
        artifact, _ = store.write_artifact(
            stage,
            StageArtifactPayload(
                kind=output.artifact_type, content={"uri": path, **metadata}
            ),
        )
        artifacts.append(artifact)
        refs.append(
            ArtifactRef(
                artifact_type=artifact.kind,
                uri=artifact.uri,
                content_sha256=f"sha256:{artifact.content_sha256}",
                metadata={
                    "artifact_id": artifact.artifact_id,
                    "port": port,
                    "source_uri": path,
                },
            )
        )
    stage = store.save(
        stage.model_copy(
            update={
                "status": "succeeded",
                "finished_at": datetime.now(UTC),
                "artifacts": artifacts,
                "output_refs": refs,
            }
        )
    )
    context = RequestContext(
        user_id="42", cookie="test-session", x_cluster=project.project.cluster
    )
    return project, run, stage, context


def _details(root, project, run, context):
    return observations.flywheel_dataset_details(
        root,
        project.project.project_id,
        project.project.conversation_id,
        "dataset",
        run.run_id,
        context,
    )


def test_small_export_lazily_counts_records_large_export_keeps_evidence(
    tmp_path, dataset_round, monkeypatch
):
    project, run, _, ctx = dataset_round
    content = b'{"a":1}\n\n{"a":2}\n'

    def read(path):
        if path.endswith("train_messages.jsonl"):
            raise EvaluationStorageTooLargeError("limit")
        return content

    storage = Mock()
    storage.read.side_effect = read
    build = Mock(return_value=storage)
    monkeypatch.setattr(observations, "build_evaluation_storage", build)
    report = _details(tmp_path, project, run, ctx)
    train, val = report.files
    assert report.graph_run_id == run.run_id and not report.report_version_ids
    assert (train.size_bytes, train.sample_count, train.distributions) == (
        None,
        5,
        {"label": {"ok": 4, "ng": 1}},
    )
    assert (val.path, val.size_bytes, val.sample_count) == (
        "/workspace/datasets/val_messages.jsonl",
        len(content),
        2,
    )
    assert build.call_args.args == (ctx,)
    assert build.call_args.kwargs["max_read_bytes"] == 256 * 1024
    assert build.call_args.kwargs["read_attempts"] == 1


def test_no_access_or_new_cluster_keeps_only_registered_data(
    tmp_path, dataset_round, monkeypatch
):
    project, run, _, ctx = dataset_round
    build = Mock(side_effect=AssertionError("No Storage access expected"))
    monkeypatch.setattr(observations, "build_evaluation_storage", build)
    for context in (
        replace(ctx, cookie=None),
        replace(ctx, x_cluster="different-cluster"),
    ):
        report = _details(tmp_path, project, run, context)
        train, val = report.files
        assert train.sample_count == 5
        assert val.path.endswith("val_messages.jsonl")
        assert val.sample_count is None and val.size_bytes is None


def test_wrong_round_release_or_newer_attempt_never_returns_other_stage(
    tmp_path, dataset_round
):
    project, run, _, ctx = dataset_round
    store = ProjectRunStore(tmp_path)
    with pytest.raises(FileNotFoundError):
        _details(
            tmp_path, project, run.model_copy(update={"run_id": str(uuid4())}), ctx
        )
    with pytest.raises(FileNotFoundError):
        observations.flywheel_dataset_details(
            tmp_path,
            project.project.project_id,
            project.project.conversation_id,
            "train",
            run.run_id,
            ctx,
        )
    store.start(
        project=project,
        node=project.graph.nodes[0],
        graph_run_id=run.run_id,
        mode="published_run",
        attempt=2,
    )
    assert not _details(tmp_path, project, run, ctx).files
    GraphRunStore(tmp_path).save(
        run.model_copy(update={"release_digest": "sha256:" + "0" * 64})
    )
    with pytest.raises(ValueError, match="digest mismatch"):
        _details(tmp_path, project, run, ctx)


def test_modified_registration_is_not_read(tmp_path, dataset_round):
    project, run, stage, ctx = dataset_round
    store = ProjectRunStore(tmp_path)
    altered = stage.output_refs[0].model_copy(
        update={
            "metadata": {
                **stage.output_refs[0].metadata,
                "source_uri": "/workspace/unrelated.jsonl",
            }
        }
    )
    store.save(
        stage.model_copy(update={"output_refs": [altered, stage.output_refs[1]]})
    )
    report = _details(tmp_path, project, run, replace(ctx, cookie=None))
    assert [file.name for file in report.files] == ["val_messages.jsonl"]


@pytest.mark.parametrize(
    ("content", "expected"), [(b"", 0), (b"{}\nnot-json", None), (b'["ok"]', None)]
)
def test_invalid_jsonl_has_no_estimated_count(content, expected):
    assert observations._jsonl_count(content) == expected
