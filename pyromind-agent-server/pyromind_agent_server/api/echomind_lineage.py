"""Read-only Project archive views; no execution or Storage refresh is scheduled."""

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from pyromind_agent_server.api.echomind_projects import _load_project
from pyromind_agent_server.api.router import get_product_runtime
from pyromind_agent_server.dependencies import check_session_api_key
from pyromind_agent_server.echomind_lineage_submission import safe_storage_uri
from pyromind_agent_server.echomind_run_lineage import (
    get_lineage_run,
    list_lineage_runs,
)
from pyromind_agent_server.echomind_stage_runs import ProjectRunStore


router = APIRouter(
    prefix="/api/echomind/projects/{project_id}/lineage",
    tags=["EchoMind Project lineage"],
    dependencies=[Depends(check_session_api_key)],
)


@router.get("/resources")
async def resources(project_id: str, request: Request) -> dict[str, Any]:
    context, project, _ = _load_project(request, project_id, require_cluster=True)
    try:
        items = await get_product_runtime(request).project_resources(
            project.project.conversation_id, project_id, context
        )
    except (FileNotFoundError, PermissionError) as exc:
        raise HTTPException(404, "Project resources not found") from exc
    return {"items": items}


@router.get("/runs")
def runs(
    project_id: str,
    request: Request,
    mode: Literal["published", "debug"] = "published",
    limit: int = Query(25, ge=1, le=100),
    cursor: UUID | None = None,
) -> dict[str, Any]:
    _, _, store = _load_project(request, project_id, require_cluster=True)
    try:
        return list_lineage_runs(
            store.root,
            project_id,
            mode=mode,
            limit=limit,
            cursor=str(cursor) if cursor else None,
        )
    except ValueError as exc:
        raise HTTPException(422, "Invalid lineage page") from exc


@router.get("/runs/{run_id}")
def run(project_id: str, run_id: UUID, request: Request) -> dict[str, Any]:
    _, _, store = _load_project(request, project_id, require_cluster=True)
    try:
        return get_lineage_run(store.root, project_id, str(run_id))
    except FileNotFoundError as exc:
        raise HTTPException(404, "Run not found in this Project") from exc


@router.get("/assets/{asset_id}")
def asset(project_id: str, asset_id: UUID, request: Request) -> dict[str, Any]:
    _, project, store = _load_project(request, project_id, require_cluster=True)
    stages = ProjectRunStore(store.root)
    try:
        doc = stages.load_artifact(
            project_id=project.project.project_id, artifact_id=str(asset_id)
        )
        if doc.artifact.project_id != project.project.project_id:
            raise FileNotFoundError
    except FileNotFoundError as exc:
        raise HTTPException(404, "Asset not found in this Project") from exc
    return {
        "asset_id": doc.artifact.artifact_id,
        "project_id": doc.artifact.project_id,
        "stage_run_id": doc.artifact.run_id,
        "node_id": doc.artifact.node_id,
        "kind": doc.artifact.kind,
        "uri": safe_storage_uri(doc.content.get("uri")),
        "registration_sha256": doc.artifact.content_sha256,
    }
