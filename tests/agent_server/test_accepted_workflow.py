from functools import partial

import httpx
import pytest

from pyromind_agent_server.accepted_workflow import (
    read_accepted_node_output,
    read_accepted_workflow,
)
from pyromind_runtime.domain.context import RequestContext


@pytest.mark.parametrize("mismatch", [True, False])
async def test_studio_task_archive_reads_authenticated_scoped_graph(
    monkeypatch, mismatch
):
    graph = {
        "extra": {"taskId": "wrong" if mismatch else "21"},
        "nodes": [],
        "edges": [],
    }

    def handle(request):
        assert request.method == "GET"
        assert request.url.path.endswith("/studio_api/api/task_workflow_result")
        assert request.url.params["task_id"] == "21"
        assert request.headers["cookie"] == "session=owner"
        assert request.headers["x-cluster"] == "cn-east-1"
        return httpx.Response(200, json={"workflow": graph})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    context = RequestContext(user_id="u", cookie="session=owner", x_cluster="cn-east-1")
    if mismatch:
        with pytest.raises(ValueError, match="different task"):
            await read_accepted_workflow("21", context)
    else:
        assert await read_accepted_workflow("21", context) == graph


@pytest.mark.parametrize("duplicate", [False, True])
async def test_studio_train_model_port_uses_same_task_and_owner(monkeypatch, duplicate):
    expected = "/workspace/train-final/final_model"
    parameters = [{"name": "model_output_path", "value": expected}]
    if duplicate:
        parameters.append({"name": "model_output_path", "value": "/workspace/other"})

    class Studio:
        def get_node_output(self, task_id, node_id):
            assert (task_id, node_id) == ("1548", "10")
            return {"exit_code": "0", "parameters": parameters}

    class Client:
        studio = Studio()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def connect(**arguments):
        assert arguments["cluster"] == "cn-east-1"
        assert arguments["auth_token"] == "owner"
        assert arguments["headers"]["authorization"] == "Bearer owner"
        return Client()

    monkeypatch.setattr(
        "pyromind_agent_server.accepted_workflow.create_workflow_api_client",
        connect,
    )
    context = RequestContext(
        user_id="u", authorization="Bearer owner", x_cluster="cn-east-1"
    )
    result = await read_accepted_node_output("1548", "10", "model_output_path", context)
    assert result == (None if duplicate else expected)
