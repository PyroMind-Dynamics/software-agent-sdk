from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from pyromind_agent_server.api.echomind_lineage import router
from pyromind_agent_server.config import Config
from pyromind_agent_server.echomind_development_lineage import build_development_archive
from pyromind_agent_server.echomind_lineage_storage import ArchiveOutbox
from pyromind_agent_server.echomind_projects import (
    ProjectGraph,
    ProjectInfo,
    ProjectRecord,
    ProjectStore,
)
from pyromind_agent_server.service_context import ProductServiceContext
from pyromind_runtime.application.versions import Versions
from pyromind_runtime.domain.capabilities import HarnessCapabilities
from pyromind_runtime.domain.experiment_execution import ExperimentExecutionView
from pyromind_runtime.domain.lineage_evidence import validate_archive_document
from pyromind_runtime.domain.snapshot import ConversationSnapshot
from pyromind_runtime.domain.task_correlation import (
    ProjectTaskReference,
    TaskCorrelation,
)
from pyromind_runtime.domain.workflow_execution import WorkflowExecutionRequest
from pyromind_runtime.infrastructure.file_artifact_snapshots import (
    FileArtifactSnapshots,
)
from pyromind_runtime.infrastructure.sqlite_version_store import SQLiteVersionStore


@pytest.fixture
def project(tmp_path):
    identity = str(uuid4())
    root = tmp_path / "projects"
    info = ProjectStore(root).save(
        ProjectInfo(
            project=ProjectRecord(
                project_id=identity,
                conversation_id=uuid4().hex,
                owner_user_id="42",
                name="Lineage test",
                description="",
                skill="experiment-planning",
                cluster="c1",
            ),
            graph=ProjectGraph(
                graph_id=str(uuid4()), project_id=identity, nodes=[], edges=[]
            ),
        )
    )
    return root, info.project


def test_new_development_attempt_keeps_receipts_and_rejects_cross_scope(
    project, tmp_path
):
    root, p = project
    dev = build_development_archive(
        root,
        Versions(
            SQLiteVersionStore(tmp_path / "v.db"),
            FileArtifactSnapshots(tmp_path / "files"),
        ),
    )
    stage = ExperimentExecutionView(
        project_id=p.project_id,
        stage_id="dataset",
        run_id="attempt-1",
        plan_sequence=2,
        plan_attempt=1,
        task_id="prepare",
        task_name="prepare",
        role_id="main",
        state="running",
        report_state="pending",
        platform_task_id="20",
    )
    corr = TaskCorrelation(
        conversation_id=p.conversation_id,
        task_kind="data_preparation",
        cluster=p.cluster,
        execution=ProjectTaskReference(
            project_id=p.project_id, task_id="prepare", attempt=1, plan_sequence=2
        ),
    )
    receipt = WorkflowExecutionRequest(
        conversation_id=p.conversation_id,
        request_id="req1",
        fingerprint="digest",
        workflow_path="studio",
        workflow={"nodes": [], "edges": []},
        summary={},
        correlation=corr,
        task_id="20",
        status="submitted",
    )
    snap = ConversationSnapshot(
        conversation_id=p.conversation_id,
        capabilities=HarnessCapabilities(),
        experiment_executions=(stage,),
    )
    opts = ArchiveOutbox(root, p.project_id)
    dev.stage("42", p.conversation_id, stage, 1)
    dev.workflow("42", snap, receipt)
    dev.workflow("42", snap, receipt)
    dev.workflow(
        "42",
        snap,
        receipt.model_copy(
            update={
                "revision": 2,
                "workflow": {"command": "DF_API_KEY=test-secret-value"},
            }
        ),
    )
    dev.stage(
        "42",
        p.conversation_id,
        stage.model_copy(
            update={
                "state": "succeeded",
                "report_state": "ready",
                "report_uri": "/workspace/datasets/research/report.json",
            }
        ),
        2,
    )
    dest = "dev/dataset/2-attempt-1"
    assert opts.entry(f"{dest}/observations/1.json")
    assert opts.entry(f"{dest}/observations/2.json")
    assert opts.entry(f"{dest}/tasks/req1/r1/workflow.json")
    assert opts.entry(f"{dest}/tasks/req1/r2/receipt.json")
    assert opts.entry(f"{dest}/tasks/req1/r2/workflow.json") is None
    assert all(
        b"test-secret-value" not in path.read_bytes()
        for path in opts.db.parent.glob("*.sqlite3*")
    )
    with pytest.raises(FileNotFoundError):
        dev.stage("99", p.conversation_id, stage, 3)
    assert not opts.entry(f"{dest}/observations/3.json")


@pytest.mark.parametrize(
    "value",
    [
        {"wandb_api_key": "test-credential"},
        {"command": "post --api-key fake-value"},
        {"script": "run --url https://example.invalid/a?X-Amz-Signature=synthetic"},
        {"env": {"DATAFLOW_API_KEY": "synthetic"}},
        {"authorization": "Basic c3ludGhldGlj"},
        {"command": 'send("Basic dXNlcjpwYXNz")'},
    ],
)
def test_credentials_never_written_as_evidence(value):
    with pytest.raises(ValueError):
        validate_archive_document(value)
    validate_archive_document(
        {"command": 'export DF_API_KEY="$param"', "wandb_api_key": "WANDB_API_KEY"}
    )
    validate_archive_document({"description": "Run the basic model evaluation."})


async def test_lineage_reads_are_owner_and_cluster_scoped(
    project, tmp_path, monkeypatch
):
    root, p = project
    monkeypatch.setenv("APP_ENV", "dev")
    app = FastAPI()
    app.state.config = Config(
        conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "ws",
        enable_session_api_key_auth=False,
        enable_pyromind_jwt_auth=False,
    )
    app.state.conversation_service = ProductServiceContext(
        conversations_dir=tmp_path / "conversations"
    )
    app.include_router(router)
    url = f"/api/echomind/projects/{p.project_id}/lineage/runs"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ok = await client.get(
            url, headers={"x-pyromind-debug-user-id": "42", "x-cluster": "c1"}
        )
        assert ok.status_code == 200 and ok.json()["items"] == []
        for user, cluster in [("42", "c2"), ("99", "c1")]:
            response = await client.get(
                url, headers={"x-pyromind-debug-user-id": user, "x-cluster": cluster}
            )
            assert response.status_code in (404, 409)
    assert not (root / p.project_id / "lineage").exists()
