from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, Request

from pyromind_agent_server.api import echomind_observations as api
from pyromind_agent_server.echomind_graph_runs import GraphRunStore, TaskRun
from pyromind_agent_server.echomind_projects import ProjectNode
from pyromind_agent_server.echomind_publication import (
    PromotionPolicy,
    PublicationStore,
    PublishedGraph,
    RuntimeRequirements,
)
from pyromind_agent_server.echomind_stage_runs import ProjectRunStore, StageRun
from pyromind_runtime.application.conversation_runtime import ConversationRuntime
from pyromind_runtime.application.train_observer import ObservationCursor, TrainObserver
from pyromind_runtime.domain.capabilities import HarnessCapabilities
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.observations import SourcePage
from pyromind_runtime.domain.snapshot import ConversationSnapshot
from pyromind_runtime.infrastructure.file_product_store import FileProductStore


@pytest.fixture
def train_round(tmp_path, monkeypatch):
    pid, stage_id, task_uuid = (str(uuid4()) for _ in range(3))
    root = tmp_path / "projects"
    release = PublishedGraph.build(
        project_id=pid,
        release_id=str(uuid4()),
        source_graph_id=str(uuid4()),
        source_graph_digest="sha256:" + "a" * 64,
        runtime_requirements=RuntimeRequirements(),
        promotion_policy=PromotionPolicy(metric="accuracy"),
        nodes=[
            ProjectNode(id="sft", title="Train", type="train", executor="train_runtime")
        ],
        edges=[],
        published_by="owner",
    )
    PublicationStore(root).save(release)
    run = GraphRunStore(root).create(
        project_id=pid,
        release_id=release.release_id,
        release_digest=release.content_sha256,
        trigger="manual",
        request_id="request",
        inputs={},
    )
    now = datetime.now(UTC)
    task = TaskRun(
        task_run_id=task_uuid,
        stage_run_id=stage_id,
        provider="pyromind.studio.training",
        provider_run_id="872",
        idempotency_key="key",
        request_digest="sha256:" + "b" * 64,
        status="running",
        submitted_at=now,
    )
    stage = StageRun(
        run_id=stage_id,
        graph_run_id=run.run_id,
        project_id=pid,
        node_id="sft",
        node_type="train",
        mode="published_run",
        executor="train_runtime",
        status="waiting_external",
        message="",
        task_runs=[task],
        created_at=now,
        started_at=now,
    )
    ProjectRunStore(root).save(stage)
    context = RequestContext(user_id="owner", profile_id="echomind", x_cluster="test")
    conv = tmp_path / "conversations" / "conversation"
    conv.mkdir(parents=True)
    FileProductStore(conv).create(
        ConversationSnapshot(
            conversation_id=conv.name, capabilities=HarnessCapabilities()
        ),
        user_id=context.user_id,
        profile_id=context.profile_id,
    )
    source = AsyncMock()
    source.read.return_value = SourcePage(
        source_run_id="test-run", next_step=1, has_more=True, points=()
    )
    runtime = ConversationRuntime(
        conv.parent,
        Mock(),
        train_observer=TrainObserver(source, ObservationCursor(b"test")),
    )
    info = SimpleNamespace(
        project=SimpleNamespace(
            project_id=pid, conversation_id=conv.name, cluster="test"
        )
    )
    load = Mock(return_value=(context, info, SimpleNamespace(root=root)))
    monkeypatch.setattr(api, "_load_project", load)
    monkeypatch.setattr(api, "get_product_runtime", lambda _: runtime)
    return root, run, stage, load, source


async def test_round_series_resolves_actual_task_and_scopes_pagination(train_round):
    root, run, stage, load, source = train_round
    task = stage.task_runs[0]
    request = Request({"type": "http"})
    args = (run.project_id, request, stage.node_id, task.task_run_id)
    page = await api.series(
        *args, keys=["loss", "nothing"], graph_run_id=UUID(run.run_id)
    )
    load.assert_called_once_with(request, run.project_id, require_cluster=True)
    assert page.graph_run_id == run.run_id and page.config_version == run.release_digest
    assert page.run_id == task.task_run_id and page.ignored_keys == ("nothing",)
    binding, metrics, *_ = source.read.await_args.args
    assert binding.task_id == task.provider_run_id and [m.key for m in metrics] == [
        "loss"
    ]
    next_task = task.model_copy(
        update={"task_run_id": str(uuid4()), "provider_run_id": "873"}
    )
    ProjectRunStore(root).save(
        stage.model_copy(update={"task_runs": [task, next_task]})
    )
    with pytest.raises(HTTPException) as exc:
        await api.series(
            run.project_id,
            Request({"type": "http"}),
            stage.node_id,
            next_task.task_run_id,
            keys=["loss"],
            cursor=page.next_cursor,
            graph_run_id=UUID(run.run_id),
        )
    assert exc.value.status_code == 422
    source.read.assert_awaited_once()


@pytest.mark.parametrize(
    "mismatch", ["graph", "node", "task", "provider", "release", "owner", "cluster"]
)
async def test_round_series_rejects_mismatched_evidence(train_round, mismatch):
    root, run, stage, load, source = train_round
    task = stage.task_runs[0]
    if mismatch == "release":
        GraphRunStore(root).save(
            run.model_copy(update={"release_digest": "sha256:" + "c" * 64})
        )
    elif mismatch == "cluster":
        GraphRunStore(root).save(run.model_copy(update={"lineage_cluster": "moved"}))
    elif mismatch == "provider":
        unrelated = task.model_copy(update={"provider": "pyromind.studio.dataset"})
        ProjectRunStore(root).save(stage.model_copy(update={"task_runs": [unrelated]}))
    elif mismatch == "owner":
        context, info, projects = load.return_value
        load.return_value = (
            replace(context, user_id="other"),
            info,
            projects,
        )
    with pytest.raises(HTTPException) as exc:
        await api.series(
            run.project_id,
            Request({"type": "http"}),
            "another" if mismatch == "node" else stage.node_id,
            str(uuid4()) if mismatch == "task" else task.task_run_id,
            graph_run_id=uuid4() if mismatch == "graph" else UUID(run.run_id),
        )
    assert exc.value.status_code == (
        422 if mismatch == "release" else 403 if mismatch == "owner" else 404
    )
    source.read.assert_not_awaited()
