"""Resolve a training metric source from a specific immutable GraphRun."""

from pathlib import Path
from uuid import UUID

from pyromind_agent_server.echomind_graph_runs import GraphRunStore
from pyromind_agent_server.echomind_run_lineage import _release
from pyromind_agent_server.echomind_stage_runs import ProjectRunStore
from pyromind_runtime.domain.observations import RunBinding


def graph_training_binding(
    projects_root: Path,
    project_id: str,
    graph_run_id: UUID,
    project_node_id: str,
    task_run_id: UUID,
    cluster: str,
) -> tuple[str, RunBinding]:
    try:
        run = GraphRunStore(projects_root).load(
            project_id=project_id, run_id=str(graph_run_id)
        )
        if run.lineage_cluster is not None and run.lineage_cluster != cluster:
            raise FileNotFoundError("Training run belongs to another cluster")
        release = _release(projects_root, run)
        if UUID(run.run_id) != graph_run_id or release.release_id != run.release_id:
            raise ValueError("Release mismatch")
        if not any(
            n.id == project_node_id and n.type == "train" for n in release.nodes
        ):
            raise FileNotFoundError("Training node is not in this release")
        stages = ProjectRunStore(projects_root).list_for_graph_run(
            project_id=project_id, graph_run_id=run.run_id
        )
        matches = [
            task
            for stage in stages
            if UUID(stage.project_id) == UUID(project_id)
            and stage.node_id == project_node_id
            and stage.node_type == "train"
            for task in stage.task_runs
            if task.task_run_id == str(task_run_id)
            and task.provider == "pyromind.studio.training"
        ]
    except ValueError as exc:
        raise ValueError("Invalid training run or frozen release evidence") from exc
    if len(matches) != 1 or not (platform_id := matches[0].provider_run_id):
        raise FileNotFoundError("Training task is not bound to this GraphRun and node")
    return release.content_sha256, RunBinding(
        project_node_id=project_node_id,
        run_id=matches[0].task_run_id,
        task_id=platform_id,
        business_status=matches[0].status,
        training_type="Train",
    )
