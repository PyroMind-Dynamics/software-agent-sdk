import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from pyromind_agent_server import echomind_tracer_observations as observations
from pyromind_agent_server.api import echomind_observations, echomind_projects
from pyromind_agent_server.dependencies import check_session_api_key
from pyromind_agent_server.echomind_projects import (
    ProjectGraph,
    ProjectInfo,
    ProjectRecord,
    ProjectStore,
)
from pyromind_agent_server.echomind_runtime_slots import (
    RuntimeSlot,
    RuntimeSlotStore,
    TracerBufferConfig,
    TracerRuntime,
)
from pyromind_runtime.domain.context import RequestContext


@pytest.fixture
def tracer_project(tmp_path):
    project_id = str(uuid4())
    context = RequestContext(user_id="owner", x_cluster="cn-east-1")
    root = tmp_path / "projects"
    ProjectStore(root).save(
        ProjectInfo(
            project=ProjectRecord(
                project_id=project_id,
                name="Project",
                description="",
                skill="test",
                owner_user_id=context.user_id,
                conversation_id=str(uuid4()),
                cluster="cn-east-1",
            ),
            graph=ProjectGraph(graph_id=str(uuid4()), project_id=project_id),
        )
    )
    tracer = TracerRuntime(
        resource_id="tracer-a",
        endpoint="https://example.test/echomind/tracer-a",
        buffer_config=TracerBufferConfig(
            trajectory_buffer_size=32,
            batch_size=5,
            time_per_round_seconds=5,
            training_save_path="/workspace/outputs",
        ),
    )
    store = RuntimeSlotStore(root)
    store.save(RuntimeSlot(project_id=project_id, tracer=tracer))
    return store, project_id, context


async def test_tracer_status_requires_owner_and_cluster_on_every_read(
    tracer_project, monkeypatch
):
    store, project_id, _ = tracer_project
    app = FastAPI()
    app.state.config = None
    app.state.echomind_tracer_observations = observations.TracerObservationReader()
    app.include_router(echomind_observations.router)
    app.dependency_overrides[check_session_api_key] = lambda: None

    def context(request: Request, _profile) -> RequestContext:
        return RequestContext(
            user_id=request.headers["test-user"], x_cluster=request.headers["x-cluster"]
        )

    monkeypatch.setattr(echomind_projects, "context_for_profile", context)
    monkeypatch.setattr(
        echomind_projects,
        "get_conversation_service",
        lambda _: SimpleNamespace(
            conversations_dir=store.projects_root.parent / "conversations"
        ),
    )
    probe = Mock(return_value=observations.TracerBufferObservation(held=0))
    monkeypatch.setattr(observations, "_probe", probe)
    url = f"/api/echomind/projects/{project_id}/observations/tracer-status"
    headers = {"test-user": "owner", "x-cluster": "cn-east-1"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(url, headers=headers)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["resource_id"] == "tracer-a"
        assert response.json()["checked_at"]
        assert response.json()["buffer"]["held"] == 0
        assert response.json()["buffer"]["capacity"] is None
        assert (await client.get(url, headers=headers)).json() == response.json()
        assert (
            await client.get(url, headers={**headers, "test-user": "another-owner"})
        ).status_code == 404
        assert (
            await client.get(url, headers={**headers, "x-cluster": "us-west-2"})
        ).status_code == 409
    probe.assert_called_once()


def test_probe_projects_only_supplied_counters(tracer_project, monkeypatch):
    store, project_id, context = tracer_project
    binding = observations._binding(
        store.projects_root, project_id, context.user_id, "cn-east-1"
    )
    assert binding is not None
    monkeypatch.setenv("PYROMIND_ECHOMIND_BASE_URL", "https://example.test")
    provider_client = MagicMock()
    provider_client.__enter__.return_value = provider_client
    provider_client.echomind.get_job.return_value.secret_key = "proxy-key"
    monkeypatch.setattr(
        observations, "get_pyromind_api_client", Mock(return_value=provider_client)
    )
    credentials = Mock()
    credentials.load.return_value = "platform-key"

    def status(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == "https://example.test/echomind/tracer-a/status"
        assert request.headers["authorization"] == "Bearer proxy-key"
        return httpx.Response(
            200, json={"collected_data_size": 3, "buffer_size": 5, "other": "redact"}
        )

    client = httpx.Client(transport=httpx.MockTransport(status))
    monkeypatch.setattr(observations.httpx, "Client", Mock(return_value=client))
    result = observations._probe(binding, context, credentials)
    assert result is not None
    assert result.model_dump(exclude_none=True) == {"collected": 3, "batch_size": 5}
    credentials.load.assert_called_once_with("owner", "cn-east-1")
    provider_client.echomind.get_job.assert_called_once_with("tracer-a")


async def test_tracer_reads_coalesce_and_discard_rebound_result(
    tracer_project, monkeypatch
):
    store, project_id, context = tracer_project
    reader = observations.TracerObservationReader()
    started, finish = threading.Event(), threading.Event()

    def probe(binding, *_args):
        if binding.resource_id == "tracer-a":
            started.set()
            assert finish.wait(2)
        return observations.TracerBufferObservation(ready_count=1)

    wrapped = Mock(side_effect=probe)
    monkeypatch.setattr(observations, "_probe", wrapped)
    kwargs = {
        "projects_root": store.projects_root,
        "project_id": project_id,
        "cluster": "cn-east-1",
        "context": context,
        "credential_store": None,
    }
    first = asyncio.create_task(reader.read(**kwargs))
    assert await asyncio.to_thread(started.wait, 2)
    try:
        old = store.load(project_id).tracer
        assert old is not None
        new = old.model_copy(
            update={
                "resource_id": "tracer-b",
                "endpoint": "https://example.test/echomind/tracer-b",
            }
        )
        store.save(RuntimeSlot(project_id=project_id, tracer=new))
    finally:
        finish.set()
    rebound = await first
    assert rebound.status == "unavailable" and rebound.resource_id == "tracer-b"
    wrapped.assert_called_once()
    current, concurrent = await asyncio.gather(
        reader.read(**kwargs), reader.read(**kwargs)
    )
    assert current.status == "available" and current.resource_id == "tracer-b"
    assert concurrent == current
    assert (await reader.read(**kwargs)) == current
    assert wrapped.call_count == 2
